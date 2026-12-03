// PyroWave video renderer for Moonlight Android.
//
// PyroWave is an intra-only wavelet codec decoded with Vulkan compute, so it cannot
// go through MediaCodec. This renderer owns a Vulkan device and a swapchain on the
// stream's Surface, lends the device to PyroWave, decodes each frame into three
// Y/Cb/Cr plane images and converts them to RGB in a fragment shader.
//
// 10-bit profiles (PyroWave HDR10 / 10-bit SDR, see Vibepollo's docs/pyrowave-protocol.md)
// decode into R16_UNORM planes. The host's HDR mode message (setHdrMode) says whether the
// samples are PQ-encoded BT.2020; the swapchain is created with the HDR10 (ST 2084) colour
// space when the surface offers it, otherwise the shader tone-maps HDR to SDR.
//
// Vulkan is loaded at runtime (libvulkan.so is not available on every Android
// version this app supports), so this library links neither libvulkan nor any
// Vulkan prototypes.

#define VK_NO_PROTOTYPES
#define VK_USE_PLATFORM_ANDROID_KHR
#include <vulkan/vulkan.h>
// pyrowave.h (C API 1.0) names the queue priority enum as Vulkan 1.4 does. The NDK's headers
// (1.3.275) have it under its extension name only; it is the same enum.
#ifndef VK_VERSION_1_4
typedef VkQueueGlobalPriorityKHR VkQueueGlobalPriority;
#endif

#include <pyrowave/pyrowave.h>

#include <android/log.h>
#include <android/native_window_jni.h>
#include <sys/system_properties.h>
#include <dlfcn.h>
#include <time.h>
#include <jni.h>

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <iterator>
#include <memory>
#include <mutex>
#include <vector>

#include "shaders_spv.h"

#define LOG_TAG "PyroWave"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

namespace {
    // Results returned to Java.
    constexpr int SUBMIT_OK = 0;
    constexpr int SUBMIT_SKIPPED = 1;
    constexpr int SUBMIT_ERROR = -1;
    // The frame lost its sequence header or part of its coarsest wavelet level with
    // a packet. Nothing is wrong with the renderer, so Java keeps it out of the
    // error budget and counts it as a dropped frame.
    constexpr int SUBMIT_SKIPPED_LOSS = 2;

    // Lossy frames are logged on the first one and then once per this many.
    constexpr uint32_t LOSSY_FRAME_LOG_INTERVAL = 300;

    constexpr uint64_t ACQUIRE_TIMEOUT_NS = 250'000'000;
    constexpr uint64_t FENCE_TIMEOUT_NS = 2'000'000'000;

    // Frame containers, told apart by their first four bytes:
    //  - "PYRW" (Pyrollo hosts): version, big-endian u16 packet count, reserved
    //    byte, then per packet a big-endian u32 length and the packet bytes.
    //  - Vibepollo record framing (first little-endian word has bit 31 set): the
    //    PyroWave sequence header, then block records and padding records
    //    (0xFFFFFFFF, word count N, N zero words) in any order; the padding is
    //    stripped and the records pushed as one buffer.
    //  - Vibepollo length-prefixed framing: little-endian u32 packet count, then
    //    per packet a little-endian u32 length and the packet bytes.
    // See Vibepollo's docs/pyrowave-protocol.md.
    //
    // moonlight-common-c delivers record-framed frames with their RTP packet
    // boundaries, zero-filling packets that never arrived. Such a frame is walked
    // packet by packet (parseRecordFrame): records that lost a byte are dropped,
    // the walk resumes at the next received packet the host flagged as starting
    // with a record, and the rest decodes with blurred detail where the loss was.
    constexpr size_t FRAME_HEADER_SIZE = 8;
    constexpr uint8_t FRAME_VERSION = 1;
    constexpr uint32_t PADDING_MAGIC = 0xFFFFFFFFu;
    // Vibepollo's retired compressed detail group; never negotiated by this client.
    constexpr uint32_t COMPRESSED_DETAIL_MAGIC = 0xFFFFFFFEu;
    constexpr size_t RECORD_HEADER_SIZE = 8;

    // Bitstream constants (pyrowave bitstream/bitstream.md)
    constexpr int DECOMPOSITION_LEVELS = 5;
    constexpr int BLOCK_SIZE = 32;
    constexpr int MINIMUM_IMAGE_SIZE = 128;

    const char *const INSTANCE_EXTENSIONS[] = {
        VK_KHR_SURFACE_EXTENSION_NAME,
        VK_KHR_ANDROID_SURFACE_EXTENSION_NAME,
    };
    const char *const DEVICE_EXTENSIONS[] = {
        VK_KHR_SWAPCHAIN_EXTENSION_NAME,
    };

#define VK_GLOBAL_FUNCTIONS(X) \
    X(CreateInstance) \
    X(EnumerateInstanceExtensionProperties) \
    X(EnumerateInstanceVersion)

#define VK_INSTANCE_FUNCTIONS(X) \
    X(DestroyInstance) \
    X(EnumeratePhysicalDevices) \
    X(GetPhysicalDeviceProperties) \
    X(GetPhysicalDeviceFormatProperties) \
    X(GetPhysicalDeviceFeatures2) \
    X(GetPhysicalDeviceQueueFamilyProperties) \
    X(GetPhysicalDeviceMemoryProperties) \
    X(CreateDevice) \
    X(GetDeviceProcAddr) \
    X(CreateAndroidSurfaceKHR) \
    X(DestroySurfaceKHR) \
    X(GetPhysicalDeviceSurfaceSupportKHR) \
    X(GetPhysicalDeviceSurfaceCapabilitiesKHR) \
    X(GetPhysicalDeviceSurfaceFormatsKHR) \
    X(GetPhysicalDeviceSurfacePresentModesKHR)

#define VK_DEVICE_FUNCTIONS(X) \
    X(DestroyDevice) \
    X(GetDeviceQueue) \
    X(DeviceWaitIdle) \
    X(CreateImage) \
    X(DestroyImage) \
    X(GetImageMemoryRequirements) \
    X(AllocateMemory) \
    X(FreeMemory) \
    X(BindImageMemory) \
    X(CreateImageView) \
    X(DestroyImageView) \
    X(CreateSampler) \
    X(DestroySampler) \
    X(CreateDescriptorSetLayout) \
    X(DestroyDescriptorSetLayout) \
    X(CreatePipelineLayout) \
    X(DestroyPipelineLayout) \
    X(CreateDescriptorPool) \
    X(DestroyDescriptorPool) \
    X(AllocateDescriptorSets) \
    X(UpdateDescriptorSets) \
    X(CreateShaderModule) \
    X(DestroyShaderModule) \
    X(CreateRenderPass) \
    X(DestroyRenderPass) \
    X(CreateGraphicsPipelines) \
    X(DestroyPipeline) \
    X(CreateFramebuffer) \
    X(DestroyFramebuffer) \
    X(CreateCommandPool) \
    X(DestroyCommandPool) \
    X(AllocateCommandBuffers) \
    X(BeginCommandBuffer) \
    X(EndCommandBuffer) \
    X(ResetCommandBuffer) \
    X(CmdPipelineBarrier) \
    X(CmdBeginRenderPass) \
    X(CmdEndRenderPass) \
    X(CmdBindPipeline) \
    X(CmdBindDescriptorSets) \
    X(CmdSetViewport) \
    X(CmdSetScissor) \
    X(CmdDraw) \
    X(CmdPushConstants) \
    X(CreateFence) \
    X(DestroyFence) \
    X(WaitForFences) \
    X(ResetFences) \
    X(CreateSemaphore) \
    X(DestroySemaphore) \
    X(QueueSubmit) \
    X(CreateSwapchainKHR) \
    X(DestroySwapchainKHR) \
    X(GetSwapchainImagesKHR) \
    X(AcquireNextImageKHR) \
    X(QueuePresentKHR) \
    X(CreateQueryPool) \
    X(DestroyQueryPool) \
    X(CmdResetQueryPool) \
    X(CmdWriteTimestamp) \
    X(GetQueryPoolResults)

    struct VulkanLoader {
        void *library = nullptr;
        PFN_vkGetInstanceProcAddr GetInstanceProcAddr = nullptr;
#define X(name) PFN_vk##name name = nullptr;
        VK_GLOBAL_FUNCTIONS(X)
        VK_INSTANCE_FUNCTIONS(X)
        VK_DEVICE_FUNCTIONS(X)
#undef X

        ~VulkanLoader() {
            if (library != nullptr) {
                dlclose(library);
            }
        }

        bool loadGlobal() {
            library = dlopen("libvulkan.so", RTLD_NOW | RTLD_LOCAL);
            if (library == nullptr) {
                LOGI("No Vulkan loader on this device");
                return false;
            }
            GetInstanceProcAddr = reinterpret_cast<PFN_vkGetInstanceProcAddr>(dlsym(library, "vkGetInstanceProcAddr"));
            if (GetInstanceProcAddr == nullptr) {
                return false;
            }
#define X(name) name = reinterpret_cast<PFN_vk##name>(GetInstanceProcAddr(VK_NULL_HANDLE, "vk" #name));
            VK_GLOBAL_FUNCTIONS(X)
#undef X
            // vkEnumerateInstanceVersion is missing on Vulkan 1.0 loaders, which is fine: 1.0 is not enough.
            return CreateInstance != nullptr && EnumerateInstanceVersion != nullptr;
        }

        bool loadInstance(VkInstance instance) {
            bool ok = true;
#define X(name) \
            name = reinterpret_cast<PFN_vk##name>(GetInstanceProcAddr(instance, "vk" #name)); \
            ok = ok && name != nullptr;
            VK_INSTANCE_FUNCTIONS(X)
#undef X
            return ok;
        }

        bool loadDevice(VkDevice device) {
            bool ok = true;
#define X(name) \
            name = reinterpret_cast<PFN_vk##name>(GetDeviceProcAddr(device, "vk" #name)); \
            ok = ok && name != nullptr;
            VK_DEVICE_FUNCTIONS(X)
#undef X
            return ok;
        }
    };

    // Features PyroWave's decode kernels use unconditionally. shaderFloat16 is optional.
    struct FeatureProbe {
        bool ok = false;
        bool float16 = false;
        uint32_t apiVersion = 0;
        char name[VK_MAX_PHYSICAL_DEVICE_NAME_SIZE] = {};
    };

    FeatureProbe probeFeatures(const VulkanLoader &vk, VkPhysicalDevice device) {
        FeatureProbe probe;
        VkPhysicalDeviceProperties props;
        vk.GetPhysicalDeviceProperties(device, &props);
        probe.apiVersion = props.apiVersion;
        std::memcpy(probe.name, props.deviceName, sizeof(probe.name));
        if (props.apiVersion < VK_API_VERSION_1_3) {
            return probe;
        }

        VkPhysicalDeviceVulkan13Features f13 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES};
        VkPhysicalDeviceVulkan12Features f12 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES};
        f12.pNext = &f13;
        VkPhysicalDeviceVulkan11Features f11 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_1_FEATURES};
        f11.pNext = &f12;
        VkPhysicalDeviceFeatures2 f2 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2};
        f2.pNext = &f11;
        vk.GetPhysicalDeviceFeatures2(device, &f2);

        // The decoder's dequant/IDWT shaders write storage images declared without a
        // format qualifier, and on devices without large texel buffers they read the
        // coefficients from a 16-bit SSBO. Both are optional features that the library
        // never enables itself (it inherits our device), so require and enable them here
        // instead of relying on drivers that tolerate the omission.
        probe.ok = f2.features.shaderInt16 && f2.features.shaderStorageImageWriteWithoutFormat &&
                   f11.storageBuffer16BitAccess &&
                   f12.storageBuffer8BitAccess && f12.timelineSemaphore &&
                   f13.subgroupSizeControl && f13.computeFullSubgroups && f13.synchronization2;
        probe.float16 = f12.shaderFloat16;
        return probe;
    }

    bool apiVersionSupported() {
        uint32_t major = 0, minor = 0, patch = 0;
        pyrowave_get_api_version(&major, &minor, &patch);
        if (major != PYROWAVE_API_VERSION_MAJOR || minor != PYROWAVE_API_VERSION_MINOR) {
            LOGE("PyroWave runtime %u.%u.%u does not match %u.%u", major, minor, patch,
                 PYROWAVE_API_VERSION_MAJOR, PYROWAVE_API_VERSION_MINOR);
            return false;
        }
        return true;
    }

    uint64_t nowUs() {
        timespec ts;
        clock_gettime(CLOCK_MONOTONIC, &ts);
        return uint64_t(ts.tv_sec) * 1000000u + uint64_t(ts.tv_nsec) / 1000u;
    }

    const char *presentModeName(VkPresentModeKHR mode) {
        switch (mode) {
            case VK_PRESENT_MODE_IMMEDIATE_KHR: return "IMMEDIATE";
            case VK_PRESENT_MODE_MAILBOX_KHR: return "MAILBOX";
            case VK_PRESENT_MODE_FIFO_KHR: return "FIFO";
            case VK_PRESENT_MODE_FIFO_RELAXED_KHR: return "FIFO_RELAXED";
            default: return "other";
        }
    }

    uint32_t readBe32(const uint8_t *p) {
        return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | uint32_t(p[3]);
    }

    // Push constants of planar_csc.frag (std430: two vec2, three int, two float).
    struct CscParams {
        float yScale, yOffset;
        float cScale, cOffset;
        int32_t matrix;       // 0 = BT.709, 1 = BT.2020 NCL
        int32_t contentPq;    // samples are PQ-encoded BT.2020 (HDR10)
        int32_t outputPq;     // swapchain colour space is HDR10 ST 2084
        float peakNits;
        float sdrWhiteNits;
    };
    static_assert(sizeof(CscParams) == 36, "CscParams must match the shader's push constant block");

    // SDR reference white on the PQ scale (ITU-R BT.2408).
    constexpr float SDR_WHITE_NITS = 203.0f;
    constexpr float DEFAULT_PEAK_NITS = 1000.0f;

    const char *colorSpaceName(VkColorSpaceKHR space) {
        switch (space) {
            case VK_COLOR_SPACE_SRGB_NONLINEAR_KHR: return "sRGB";
            case VK_COLOR_SPACE_HDR10_ST2084_EXT: return "HDR10 ST2084";
            case VK_COLOR_SPACE_BT2020_LINEAR_EXT: return "BT.2020 linear";
            case VK_COLOR_SPACE_EXTENDED_SRGB_LINEAR_EXT: return "extended sRGB linear";
            case VK_COLOR_SPACE_DISPLAY_P3_NONLINEAR_EXT: return "Display P3";
            default: return "other";
        }
    }

    struct Plane {
        VkImage image = VK_NULL_HANDLE;
        VkDeviceMemory memory = VK_NULL_HANDLE;
        VkImageView view = VK_NULL_HANDLE;
        uint32_t width = 0;
        uint32_t height = 0;
    };

    // The part of a frame one RTP packet carried, whether that packet was lost (its
    // bytes are then zero-filled and meaningless) and whether the host flagged it as
    // starting with a record. Packets tile the frame in order.
    struct PacketSegment {
        size_t offset;
        size_t size;
        bool lost;
        bool recordStart;
    };

    // A byte range of the frame holding whole records and no padding
    struct RecordSpan {
        size_t offset;
        size_t size;
    };

    struct RecordFrame {
        std::vector<RecordSpan> spans;
        // Block records passed on (excluding the sequence header and padding)
        uint32_t blockRecords = 0;
        // total_blocks from the sequence header
        uint32_t announcedBlocks = 0;
        bool sequenceHeaderSeen = false;
        uint32_t paddingBytes = 0;
        // Some records were lost with their packets
        bool partial = false;
        // Every coarsest-level block arrived (always true when not partial)
        bool coarseLevelIntact = true;

        // Keeps the span allocation across frames
        void reset() {
            spans.clear();
            blockRecords = announcedBlocks = paddingBytes = 0;
            sequenceHeaderSeen = partial = false;
            coarseLevelIntact = true;
        }
    };

    int alignedExtent(int extent) {
        const int aligned = (extent + BLOCK_SIZE - 1) / BLOCK_SIZE * BLOCK_SIZE;
        return std::max(aligned, MINIMUM_IMAGE_SIZE);
    }

    // Number of blocks in the coarsest wavelet level (all four bands of every
    // component), which PyroWave indexes first. A frame missing any of them decodes
    // with extreme artifacts.
    uint32_t coarseBlockCount(int width, int height) {
        const int bandWidth = alignedExtent(width) >> DECOMPOSITION_LEVELS;
        const int bandHeight = alignedExtent(height) >> DECOMPOSITION_LEVELS;
        const uint32_t perBand = uint32_t((bandWidth + BLOCK_SIZE - 1) / BLOCK_SIZE) *
                                 uint32_t((bandHeight + BLOCK_SIZE - 1) / BLOCK_SIZE);
        // Four bands of three components (only level 0 drops 4:2:0 chroma)
        return perBand * 4 * 3;
    }

    // Number of 32x32 blocks a frame of this geometry can index: five wavelet levels
    // of each component, 4:2:0 omits chroma level 0.
    uint32_t maxBlockCount(int width, int height, bool chroma444) {
        const int alignedWidth = alignedExtent(width);
        const int alignedHeight = alignedExtent(height);
        uint32_t blocks = 0;
        for (int level = 0; level < DECOMPOSITION_LEVELS; level++) {
            const int bandWidth = alignedWidth >> (level + 1);
            const int bandHeight = alignedHeight >> (level + 1);
            const uint32_t perBand = uint32_t((bandWidth + BLOCK_SIZE - 1) / BLOCK_SIZE) *
                                     uint32_t((bandHeight + BLOCK_SIZE - 1) / BLOCK_SIZE);
            const uint32_t bands = level == DECOMPOSITION_LEVELS - 1 ? 4 : 3;
            const uint32_t components = (level == 0 && !chroma444) ? 1 : 3;
            blocks += perBand * bands * components;
        }
        return blocks;
    }

    // The frame's packets, looked up by byte offset
    class PacketMap {
    public:
        explicit PacketMap(const std::vector<PacketSegment> &segments) : segments(segments) {
            for (const auto &segment : segments) {
                anyLostPacket |= segment.lost;
            }
        }

        bool anyLost() const {
            return anyLostPacket;
        }

        // Whether any byte of [start, end) was lost
        bool lost(size_t start, size_t end) const {
            // Most frames are intact: skip the packet lookup for every record then.
            if (!anyLostPacket) {
                return false;
            }
            for (size_t i = indexOf(start); i < segments.size() && segments[i].offset < end; i++) {
                if (segments[i].lost) {
                    return true;
                }
            }
            return false;
        }

        // Whether [start, end) came in a single packet
        bool withinOnePacket(size_t start, size_t end) const {
            const size_t i = indexOf(start);
            return i < segments.size() && end <= segments[i].offset + segments[i].size;
        }

        // Frame bytes a full RTP packet carries: the first packet is full whenever
        // another follows, and also carried the 8-byte frame header. SIZE_MAX when
        // unknown (a single packet).
        size_t payloadSize() const {
            return segments.size() >= 2 ? segments[0].size + 8 : SIZE_MAX;
        }

        // Whether the host flags the packets that start with a record (it always
        // flags the first, which starts with the sequence header)
        bool recordStartsFlagged() const {
            return !segments.empty() && segments[0].recordStart;
        }

        // Start of the first received packet after pos (flagged as starting with a
        // record when flagRequired), or SIZE_MAX
        size_t nextReceivedStart(size_t pos, bool flagRequired) const {
            for (size_t i = indexOf(pos) + 1; i < segments.size(); i++) {
                if (!segments[i].lost && (segments[i].recordStart || !flagRequired)) {
                    return segments[i].offset;
                }
            }
            return SIZE_MAX;
        }

    private:
        // Index of the segment holding pos (segments tile the frame)
        size_t indexOf(size_t pos) const {
            // Record traversal moves forward, often looking up the same packet
            // several times: advance from the last hit instead of searching.
            if (pos >= segments[index].offset) {
                while (index + 1 < segments.size() && segments[index + 1].offset <= pos) {
                    ++index;
                }
                return index;
            }
            auto it = std::upper_bound(segments.begin(), segments.end(), pos,
                                       [](size_t value, const PacketSegment &segment) { return value < segment.offset; });
            if (it == segments.begin()) {
                return segments.size();
            }
            index = size_t(it - segments.begin()) - 1;
            return index;
        }

        const std::vector<PacketSegment> &segments;
        bool anyLostPacket = false;
        mutable size_t index = 0;
    };

    class Renderer {
    public:
        ~Renderer() {
            destroy();
        }

        bool create(ANativeWindow *nativeWindow, int streamWidth, int streamHeight, int frameRate, bool fullChroma,
                    bool tenBitPlanes) {
            window = nativeWindow;
            chroma444 = fullChroma;
            tenBit = tenBitPlanes;
            frameRateHz = frameRate > 0 ? frameRate : 60;
            width = uint32_t(streamWidth);
            height = uint32_t(streamHeight);
            return apiVersionSupported() && createInstanceAndSurface() && createDevice() &&
                   createDecoder() && createPlanes() && createSwapchain() && createPipeline() &&
                   createFrameResources();
        }

        // The host's HDR mode: the 10-bit samples are PQ-encoded BT.2020 (true) or 10-bit SDR
        // (false). Called from the control stream thread; present() reads it per frame.
        void setHdrMode(bool enabled, float peakNits) {
            if (!tenBit && enabled) {
                LOGW("HDR mode requested on an 8-bit PyroWave stream; ignored");
                return;
            }
            const bool was = contentPq.exchange(enabled);
            peakNitsAtomic.store(peakNits > 0.0f ? peakNits : DEFAULT_PEAK_NITS);
            if (was != enabled) {
                LOGI("HDR mode %s (peak %.0f nits, swapchain %s)", enabled ? "on: BT.2020 PQ" : "off: 10-bit SDR",
                     peakNitsAtomic.load(), outputPq ? "HDR10" : "SDR");
            }
        }

        int submit(const uint8_t *data, size_t length) {
            framePresented = false;
            // Every frame is complete and independent, so start each one from a
            // cleared decoder. This also sidesteps PyroWave's 3-bit sequence
            // counter, which would treat the first frame after four or more
            // consecutive network drops as stale and silently skip it.
            pyrowave_decoder_clear(decoder);
            if (!pushFrame(data, length)) {
                pyrowave_decoder_clear(decoder);
                return SUBMIT_SKIPPED;
            }
            // Intra-only: a frame missing packets still decodes, with lost detail.
            if (!pyrowave_decoder_decode_is_ready(decoder, true)) {
                return SUBMIT_SKIPPED;
            }
            return present() ? (framePresented ? SUBMIT_OK : SUBMIT_SKIPPED) : SUBMIT_ERROR;
        }

        // Per-packet delivery: packets tile [0, length) in order and criticalPackets is
        // the host's count of leading packets holding the sequence header and coarsest
        // wavelet level (0 if unknown). A frame that lost only detail records decodes
        // without them; one that lost its critical prefix is SUBMIT_SKIPPED_LOSS.
        int submit(const uint8_t *data, size_t length, const std::vector<PacketSegment> &packets,
                   size_t criticalPackets) {
            framePresented = false;
            const int ready = decodeFrame(data, length, packets, criticalPackets);
            if (ready != SUBMIT_OK) {
                return ready;
            }
            return present() ? (framePresented ? SUBMIT_OK : SUBMIT_SKIPPED) : SUBMIT_ERROR;
        }

        // Pushes the frame into the cleared decoder and says whether it can be decoded:
        // SUBMIT_OK, SUBMIT_SKIPPED (malformed, or nothing decodable arrived) or
        // SUBMIT_SKIPPED_LOSS. A frame without a packet map takes the legacy path.
        int decodeFrame(const uint8_t *data, size_t length, const std::vector<PacketSegment> &packets,
                        size_t criticalPackets) {
            pyrowave_decoder_clear(decoder);
            bool anyLost = false;
            for (const auto &packet : packets) {
                anyLost |= packet.lost;
            }
            // The first packet carries the sequence header; without it nothing decodes
            // (moonlight-common-c never delivers a frame whose first packet was lost).
            if (!packets.empty() && packets[0].lost) {
                noteLossyFrame(packets, "skipped: sequence header lost");
                return SUBMIT_SKIPPED_LOSS;
            }
            if (packets.empty() || length < RECORD_HEADER_SIZE || (readLe32(data) & 0x80000000u) == 0) {
                // Only record framing survives packet loss: the other containers carry
                // their packet lengths in-band and cannot be resynchronised.
                if (anyLost) {
                    noteLossyFrame(packets, "skipped: not record framing");
                    warnFraming("Dropping a frame with packet loss: container is not record framing");
                    return SUBMIT_SKIPPED;
                }
                if (!pushFrame(data, length) || !pyrowave_decoder_decode_is_ready(decoder, true)) {
                    pyrowave_decoder_clear(decoder);
                    return SUBMIT_SKIPPED;
                }
                return SUBMIT_OK;
            }

            RecordFrame &frame = recordFrame;
            if (!parseRecordFrame(data, length, packets, criticalPackets, frame)) {
                pyrowave_decoder_clear(decoder);
                return SUBMIT_SKIPPED;
            }
            if (frame.partial) {
                noteLossyFrame(packets, frame.coarseLevelIntact ? "decoded without them" : "skipped: coarsest level lost");
            }
            // The host protects the coarsest level with parity and nothing else, so every
            // other loss decodes as blur over the area it covered. PyroWave's own readiness
            // check cannot tell a lost block from an all-zero one that was never sent.
            if (!frame.coarseLevelIntact) {
                return SUBMIT_SKIPPED_LOSS;
            }
            if (!pushRecordSpans(data, frame)) {
                pyrowave_decoder_clear(decoder);
                return SUBMIT_SKIPPED;
            }
            if (!frame.partial) {
                if (!pyrowave_decoder_decode_is_ready(decoder, true)) {
                    return SUBMIT_SKIPPED;
                }
            } else if (!pyrowave_decoder_decode_is_ready_with_sideband(decoder, true, 0, 0.0f, nullptr, 0)) {
                warnFraming("Dropping a frame with packet loss: no decodable blocks arrived");
                return SUBMIT_SKIPPED;
            }
            return SUBMIT_OK;
        }

    private:
        bool check(VkResult result, const char *what) {
            if (result != VK_SUCCESS) {
                LOGE("%s failed: %d", what, result);
                return false;
            }
            return true;
        }

        bool createInstanceAndSurface() {
            if (!vk.loadGlobal()) {
                return false;
            }
            uint32_t loaderVersion = 0;
            vk.EnumerateInstanceVersion(&loaderVersion);
            if (loaderVersion < VK_API_VERSION_1_3) {
                LOGE("Vulkan loader %u.%u is older than 1.3", VK_API_VERSION_MAJOR(loaderVersion), VK_API_VERSION_MINOR(loaderVersion));
                return false;
            }

            // These create infos stay alive for the device's lifetime: PyroWave reads them.
            appInfo = {VK_STRUCTURE_TYPE_APPLICATION_INFO};
            appInfo.pApplicationName = "Moonlight";
            appInfo.apiVersion = VK_API_VERSION_1_3;
            instanceExtensions.assign(std::begin(INSTANCE_EXTENSIONS), std::end(INSTANCE_EXTENSIONS));
            // Debug override for the HDR output path: `adb shell setprop debug.pyrowave.hdr_output sdr`
            // (always tone-map to an SDR swapchain) or `hdr` (ask for an HDR10 swapchain even for
            // 8-bit streams, which then get SDR-to-PQ). Default: HDR10 swapchain for 10-bit streams.
            char hdrOutput[PROP_VALUE_MAX] = {};
            if (__system_property_get("debug.pyrowave.hdr_output", hdrOutput) > 0) {
                LOGI("PyroWave HDR output override: %s", hdrOutput);
            }
            wantHdrSwapchain = strcmp(hdrOutput, "sdr") != 0 && (tenBit || strcmp(hdrOutput, "hdr") == 0);
            if (wantHdrSwapchain) {
                // VK_EXT_swapchain_colorspace exposes the HDR10 colour space; without it only sRGB exists.
                uint32_t extCount = 0;
                vk.EnumerateInstanceExtensionProperties(nullptr, &extCount, nullptr);
                std::vector<VkExtensionProperties> exts(extCount);
                vk.EnumerateInstanceExtensionProperties(nullptr, &extCount, exts.data());
                const bool colorSpaceExt = std::any_of(exts.begin(), exts.end(), [](const VkExtensionProperties &e) {
                    return strcmp(e.extensionName, VK_EXT_SWAPCHAIN_COLOR_SPACE_EXTENSION_NAME) == 0;
                });
                if (colorSpaceExt) {
                    instanceExtensions.push_back(VK_EXT_SWAPCHAIN_COLOR_SPACE_EXTENSION_NAME);
                } else {
                    LOGI("No VK_EXT_swapchain_colorspace; HDR will be tone-mapped to SDR");
                    wantHdrSwapchain = false;
                }
            }
            instanceInfo = {VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
            instanceInfo.pApplicationInfo = &appInfo;
            instanceInfo.enabledExtensionCount = uint32_t(instanceExtensions.size());
            instanceInfo.ppEnabledExtensionNames = instanceExtensions.data();
            if (!check(vk.CreateInstance(&instanceInfo, nullptr, &instance), "vkCreateInstance")) {
                return false;
            }
            if (!vk.loadInstance(instance)) {
                LOGE("Vulkan instance is missing required functions");
                // destroy() must not call through missing pointers.
                auto destroyInstance = reinterpret_cast<PFN_vkDestroyInstance>(vk.GetInstanceProcAddr(instance, "vkDestroyInstance"));
                if (destroyInstance != nullptr) {
                    destroyInstance(instance, nullptr);
                }
                instance = VK_NULL_HANDLE;
                return false;
            }

            VkAndroidSurfaceCreateInfoKHR surfaceInfo = {VK_STRUCTURE_TYPE_ANDROID_SURFACE_CREATE_INFO_KHR};
            surfaceInfo.window = window;
            return check(vk.CreateAndroidSurfaceKHR(instance, &surfaceInfo, nullptr, &surface), "vkCreateAndroidSurfaceKHR");
        }

        bool createDevice() {
            uint32_t count = 0;
            vk.EnumeratePhysicalDevices(instance, &count, nullptr);
            std::vector<VkPhysicalDevice> devices(count);
            vk.EnumeratePhysicalDevices(instance, &count, devices.data());

            FeatureProbe chosenProbe;
            for (auto device : devices) {
                auto probe = probeFeatures(vk, device);
                if (!probe.ok) {
                    LOGI("Skipping %s: missing the PyroWave feature set", probe.name);
                    continue;
                }
                uint32_t familyCount = 0;
                vk.GetPhysicalDeviceQueueFamilyProperties(device, &familyCount, nullptr);
                std::vector<VkQueueFamilyProperties> families(familyCount);
                vk.GetPhysicalDeviceQueueFamilyProperties(device, &familyCount, families.data());
                for (uint32_t i = 0; i < familyCount; ++i) {
                    VkBool32 presentable = VK_FALSE;
                    vk.GetPhysicalDeviceSurfaceSupportKHR(device, i, surface, &presentable);
                    // The library maps its compute and transfer queues onto this family and
                    // refuses one without COMPUTE, so require it up front.
                    if ((families[i].queueFlags & (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT)) ==
                                (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT) && presentable) {
                        physicalDevice = device;
                        queueFamily = i;
                        timestampsSupported = families[i].timestampValidBits > 0;
                        const uint32_t timestampBits = families[i].timestampValidBits;
                        timestampMask = timestampBits == 0 ? 0 : UINT64_MAX >> (64 - timestampBits);
                        chosenProbe = probe;
                        break;
                    }
                }
                if (physicalDevice != VK_NULL_HANDLE) {
                    break;
                }
            }
            if (physicalDevice == VK_NULL_HANDLE) {
                LOGE("No Vulkan 1.3 device can decode PyroWave and present to this surface");
                return false;
            }

            queuePriority = 1.0f;
            queueInfo = {VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
            queueInfo.queueFamilyIndex = queueFamily;
            queueInfo.queueCount = 1;
            queueInfo.pQueuePriorities = &queuePriority;

            features13 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES};
            features13.synchronization2 = VK_TRUE;
            features13.subgroupSizeControl = VK_TRUE;
            features13.computeFullSubgroups = VK_TRUE;
            features12 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES};
            features12.pNext = &features13;
            features12.timelineSemaphore = VK_TRUE;
            features12.storageBuffer8BitAccess = VK_TRUE;
            features12.shaderFloat16 = chosenProbe.float16 ? VK_TRUE : VK_FALSE;
            features11 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_1_FEATURES};
            features11.pNext = &features12;
            features11.storageBuffer16BitAccess = VK_TRUE;
            features2 = {VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2};
            features2.pNext = &features11;
            features2.features.shaderInt16 = VK_TRUE;
            features2.features.shaderStorageImageWriteWithoutFormat = VK_TRUE;

            deviceInfo = {VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
            deviceInfo.pNext = &features2;
            deviceInfo.queueCreateInfoCount = 1;
            deviceInfo.pQueueCreateInfos = &queueInfo;
            deviceInfo.enabledExtensionCount = uint32_t(std::size(DEVICE_EXTENSIONS));
            deviceInfo.ppEnabledExtensionNames = DEVICE_EXTENSIONS;
            if (!check(vk.CreateDevice(physicalDevice, &deviceInfo, nullptr, &device), "vkCreateDevice")) {
                return false;
            }
            if (!vk.loadDevice(device)) {
                LOGE("Vulkan device is missing required functions");
                auto destroyDevice = reinterpret_cast<PFN_vkDestroyDevice>(vk.GetDeviceProcAddr(device, "vkDestroyDevice"));
                if (destroyDevice != nullptr) {
                    destroyDevice(device, nullptr);
                }
                device = VK_NULL_HANDLE;
                return false;
            }
            vk.GetDeviceQueue(device, queueFamily, 0, &queue);
            VkPhysicalDeviceProperties props;
            vk.GetPhysicalDeviceProperties(physicalDevice, &props);
            timestampPeriodNs = props.limits.timestampPeriod;

            LOGI("%s on Vulkan %u.%u (float16: %d)", chosenProbe.name, VK_API_VERSION_MAJOR(chosenProbe.apiVersion),
                 VK_API_VERSION_MINOR(chosenProbe.apiVersion), chosenProbe.float16);
            return true;
        }

        bool createDecoder() {
            // Debug override for PyroWave's wavelet precision (0 = FP16, 1 = default mixed,
            // 2 = FP32), e.g. `adb shell setprop debug.pyrowave.precision 0`. PyroWave reads it
            // once per process, so restart the app after changing it.
            char precision[PROP_VALUE_MAX] = {};
            if (__system_property_get("debug.pyrowave.precision", precision) > 0) {
                setenv("PYROWAVE_PRECISION", precision, 1);
                LOGI("PyroWave precision override: %s", precision);
            }

            pyrowave_device_create_queue_info pyroQueue = {queue, queueFamily, 0};
            pyrowave_device_create_info info = {};
            info.GetInstanceProcAddr = vk.GetInstanceProcAddr;
            info.instance = instance;
            info.physical_device = physicalDevice;
            info.device = device;
            info.instance_create_info = &instanceInfo;
            info.device_create_info = &deviceInfo;
            info.queue_info = &pyroQueue;
            info.queue_info_count = 1;
            // All submissions happen on the decode thread, so no queue lock is needed.
            auto result = pyrowave_create_device(&info, &pyroDevice);
            if (result != PYROWAVE_SUCCESS) {
                LOGE("pyrowave_create_device failed: %d", result);
                return false;
            }
            // Mobile GPUs (Adreno, Mali) decode much faster with PyroWave's fragment path,
            // which runs the inverse DWT in render passes instead of compute shaders.
            fragmentPath = pyrowave_decoder_device_prefers_fragment_path(pyroDevice);
            // Debug override: `adb shell setprop debug.pyrowave.path compute|fragment`.
            char path[PROP_VALUE_MAX] = {};
            if (__system_property_get("debug.pyrowave.path", path) > 0) {
                if (strcmp(path, "compute") == 0) {
                    fragmentPath = false;
                } else if (strcmp(path, "fragment") == 0) {
                    fragmentPath = true;
                }
                LOGI("PyroWave decode path override: %s", path);
            }
            // Command buffers are recorded for the graphics queue, which also does compute.
            pyrowave_device_set_queue_type(pyroDevice, fragmentPath ? VK_QUEUE_GRAPHICS_BIT : VK_QUEUE_COMPUTE_BIT);

            pyrowave_decoder_create_info decoderInfo = {};
            decoderInfo.device = pyroDevice;
            decoderInfo.width = int(width);
            decoderInfo.height = int(height);
            decoderInfo.chroma = chroma444 ? PYROWAVE_CHROMA_SUBSAMPLING_444 : PYROWAVE_CHROMA_SUBSAMPLING_420;
            // The decoder writes the planes (as storage images or render targets) and the
            // CSC pass samples them directly.
            decoderInfo.fragment_path = fragmentPath;
            LOGI("Using the PyroWave %s decode path", fragmentPath ? "fragment" : "compute");
            result = pyrowave_decoder_create(&decoderInfo, &decoder);
            if (result != PYROWAVE_SUCCESS) {
                LOGE("pyrowave_decoder_create failed: %d", result);
                return false;
            }
            return true;
        }

        bool createPlane(Plane &plane, uint32_t planeWidth, uint32_t planeHeight) {
            plane.width = planeWidth;
            plane.height = planeHeight;

            VkImageCreateInfo imageInfo = {VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
            VkFormatProperties formatProps = {};
            vk.GetPhysicalDeviceFormatProperties(physicalDevice, planeFormat(), &formatProps);
            const VkFormatFeatureFlags needed =
                    (fragmentPath ? VK_FORMAT_FEATURE_COLOR_ATTACHMENT_BIT : VK_FORMAT_FEATURE_STORAGE_IMAGE_BIT) |
                    VK_FORMAT_FEATURE_SAMPLED_IMAGE_BIT | VK_FORMAT_FEATURE_SAMPLED_IMAGE_FILTER_LINEAR_BIT;
            if ((formatProps.optimalTilingFeatures & needed) != needed) {
                // Storage-image support for R8/R16 is optional in the spec; creating the image
                // anyway would be invalid use rather than a clean failure.
                LOGE("Plane format %u lacks the %s support this path needs (features 0x%x)",
                     unsigned(planeFormat()), fragmentPath ? "colour attachment" : "storage image",
                     unsigned(formatProps.optimalTilingFeatures));
                return false;
            }
            imageInfo.imageType = VK_IMAGE_TYPE_2D;
            imageInfo.format = planeFormat();
            imageInfo.extent = {planeWidth, planeHeight, 1};
            imageInfo.mipLevels = 1;
            imageInfo.arrayLayers = 1;
            imageInfo.samples = VK_SAMPLE_COUNT_1_BIT;
            imageInfo.tiling = VK_IMAGE_TILING_OPTIMAL;
            imageInfo.usage = (fragmentPath ? VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT : VK_IMAGE_USAGE_STORAGE_BIT) |
                              VK_IMAGE_USAGE_SAMPLED_BIT;
            imageInfo.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
            imageInfo.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
            if (!check(vk.CreateImage(device, &imageInfo, nullptr, &plane.image), "vkCreateImage")) {
                return false;
            }

            VkMemoryRequirements requirements;
            vk.GetImageMemoryRequirements(device, plane.image, &requirements);
            VkPhysicalDeviceMemoryProperties memoryProps;
            vk.GetPhysicalDeviceMemoryProperties(physicalDevice, &memoryProps);
            uint32_t typeIndex = UINT32_MAX;
            for (uint32_t i = 0; i < memoryProps.memoryTypeCount; ++i) {
                if ((requirements.memoryTypeBits & (1u << i)) &&
                    (memoryProps.memoryTypes[i].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT)) {
                    typeIndex = i;
                    break;
                }
            }
            if (typeIndex == UINT32_MAX) {
                LOGE("No device-local memory for a plane image");
                return false;
            }
            VkMemoryAllocateInfo allocInfo = {VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
            allocInfo.allocationSize = requirements.size;
            allocInfo.memoryTypeIndex = typeIndex;
            if (!check(vk.AllocateMemory(device, &allocInfo, nullptr, &plane.memory), "vkAllocateMemory") ||
                !check(vk.BindImageMemory(device, plane.image, plane.memory, 0), "vkBindImageMemory")) {
                return false;
            }

            VkImageViewCreateInfo viewInfo = {VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
            viewInfo.image = plane.image;
            viewInfo.viewType = VK_IMAGE_VIEW_TYPE_2D;
            viewInfo.format = planeFormat();
            viewInfo.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
            return check(vk.CreateImageView(device, &viewInfo, nullptr, &plane.view), "vkCreateImageView");
        }

        // 10-bit code values need more than 8 bits per sample; PyroWave writes any UNORM format.
        VkFormat planeFormat() const {
            return tenBit ? VK_FORMAT_R16_UNORM : VK_FORMAT_R8_UNORM;
        }

        bool createPlanes() {
            // The CSC shader samples chroma with normalised coordinates, so full-size
            // (4:4:4) planes need no shader change; its siting offset turns itself off.
            const uint32_t chromaWidth = chroma444 ? width : width / 2;
            const uint32_t chromaHeight = chroma444 ? height : height / 2;
            return createPlane(planes[0], width, height) &&
                   createPlane(planes[1], chromaWidth, chromaHeight) &&
                   createPlane(planes[2], chromaWidth, chromaHeight);
        }

        bool createSwapchain() {
            VkSurfaceCapabilitiesKHR caps;
            if (!check(vk.GetPhysicalDeviceSurfaceCapabilitiesKHR(physicalDevice, surface, &caps), "surface capabilities")) {
                return false;
            }
            if (caps.currentExtent.width == 0 || caps.currentExtent.height == 0) {
                LOGW("Surface has no extent yet");
                return false;
            }
            if (caps.currentExtent.width < 16 || caps.currentExtent.height < 16) {
                // A SurfaceTexture that was never given a default buffer size reports 1x1:
                // the stream would be decoded into a single pixel. The Java side sizes it.
                LOGE("Surface extent %ux%u is too small for a %ux%u stream (unsized SurfaceTexture?)",
                     caps.currentExtent.width, caps.currentExtent.height, width, height);
                return false;
            }

            if (swapchainFormat == VK_FORMAT_UNDEFINED) {
                uint32_t formatCount = 0;
                if (!check(vk.GetPhysicalDeviceSurfaceFormatsKHR(physicalDevice, surface, &formatCount, nullptr),
                           "surface format count")) {
                    return false;
                }
                std::vector<VkSurfaceFormatKHR> formats(formatCount);
                if (formatCount != 0 &&
                    !check(vk.GetPhysicalDeviceSurfaceFormatsKHR(physicalDevice, surface, &formatCount, formats.data()),
                           "surface formats")) {
                    return false;
                }
                formats.resize(formatCount);
                if (formats.empty()) {
                    LOGE("Surface reports no formats");
                    return false;
                }
                // Prefer UNORM: the shader produces display-encoded values (gamma BT.709
                // for an sRGB swapchain, PQ BT.2020 for an HDR10 one). An HDR10 swapchain is only
                // offered by surfaces that reach an HDR-capable display, so 10-bit streams try it
                // first; otherwise the shader tone-maps.
                auto chosen = formats[0];
                bool found = false;
                if (wantHdrSwapchain) {
                    for (const auto &format : formats) {
                        if (format.colorSpace == VK_COLOR_SPACE_HDR10_ST2084_EXT &&
                            (format.format == VK_FORMAT_A2B10G10R10_UNORM_PACK32 ||
                             format.format == VK_FORMAT_A2R10G10B10_UNORM_PACK32 ||
                             format.format == VK_FORMAT_R16G16B16A16_SFLOAT)) {
                            chosen = format;
                            found = true;
                            break;
                        }
                    }
                    if (!found) {
                        LOGI("Surface offers no HDR10 swapchain; HDR will be tone-mapped to SDR");
                    }
                }
                if (!found && tenBit) {
                    // 10-bit content on an SDR display: Android surfaces usually offer a
                    // 10-bit UNORM swapchain too, which keeps the gradients the decoder
                    // produced instead of banding them at the swapchain.
                    for (const auto &format : formats) {
                        if (format.colorSpace == VK_COLOR_SPACE_SRGB_NONLINEAR_KHR &&
                            (format.format == VK_FORMAT_A2B10G10R10_UNORM_PACK32 ||
                             format.format == VK_FORMAT_A2R10G10B10_UNORM_PACK32)) {
                            chosen = format;
                            found = true;
                            break;
                        }
                    }
                }
                if (!found) {
                    for (const auto &format : formats) {
                        if (format.colorSpace == VK_COLOR_SPACE_SRGB_NONLINEAR_KHR &&
                            (format.format == VK_FORMAT_R8G8B8A8_UNORM || format.format == VK_FORMAT_B8G8R8A8_UNORM)) {
                            chosen = format;
                            found = true;
                            break;
                        }
                    }
                }
                if (!found) {
                    // AOSP always offers 8-bit UNORM. For other implementations,
                    // accept only formats and colour spaces this shader can produce.
                    // An sRGB attachment would encode the shader output a second time.
                    for (const auto &format : formats) {
                        if (format.colorSpace == VK_COLOR_SPACE_SRGB_NONLINEAR_KHR &&
                            (format.format == VK_FORMAT_A2B10G10R10_UNORM_PACK32 ||
                             format.format == VK_FORMAT_A2R10G10B10_UNORM_PACK32 ||
                             format.format == VK_FORMAT_R16G16B16A16_SFLOAT)) {
                            chosen = format;
                            found = true;
                            break;
                        }
                    }
                }
                if (!found) {
                    LOGE("Surface offers no supported SDR or HDR10 colour format");
                    return false;
                }
                swapchainFormat = chosen.format;
                swapchainColorSpace = chosen.colorSpace;
                outputPq = swapchainColorSpace == VK_COLOR_SPACE_HDR10_ST2084_EXT;
                LOGI("Swapchain format %d, colour space %s%s", int(swapchainFormat), colorSpaceName(swapchainColorSpace),
                     outputPq ? " (HDR10 output)" : "");

                uint32_t modeCount = 0;
                vk.GetPhysicalDeviceSurfacePresentModesKHR(physicalDevice, surface, &modeCount, nullptr);
                std::vector<VkPresentModeKHR> modes(modeCount);
                vk.GetPhysicalDeviceSurfacePresentModesKHR(physicalDevice, surface, &modeCount, modes.data());
                // MAILBOX shows the newest frame without tearing where available.
                presentMode = std::find(modes.begin(), modes.end(), VK_PRESENT_MODE_MAILBOX_KHR) != modes.end() ?
                    VK_PRESENT_MODE_MAILBOX_KHR : VK_PRESENT_MODE_FIFO_KHR;
            }

            uint32_t imageCount = caps.minImageCount + 1;
            if (caps.maxImageCount > 0) {
                imageCount = std::min(imageCount, caps.maxImageCount);
            }

            VkSwapchainCreateInfoKHR info = {VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR};
            info.surface = surface;
            info.minImageCount = imageCount;
            info.imageFormat = swapchainFormat;
            info.imageColorSpace = swapchainColorSpace;
            info.imageExtent = caps.currentExtent;
            info.imageArrayLayers = 1;
            info.imageUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT;
            info.imageSharingMode = VK_SHARING_MODE_EXCLUSIVE;
            // The shader draws unrotated; let the compositor rotate like it does for MediaCodec.
            info.preTransform = (caps.supportedTransforms & VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR) ?
                VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR : caps.currentTransform;
            info.compositeAlpha = (caps.supportedCompositeAlpha & VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR) ?
                VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR : VK_COMPOSITE_ALPHA_INHERIT_BIT_KHR;
            info.presentMode = presentMode;
            info.clipped = VK_TRUE;
            info.oldSwapchain = swapchain;

            VkSwapchainKHR newSwapchain = VK_NULL_HANDLE;
            const auto created = vk.CreateSwapchainKHR(device, &info, nullptr, &newSwapchain);
            // Passing oldSwapchain retires it even if creation fails. recreateSwapchain()
            // already waited for idle, so release it on both paths and retry with null.
            destroySwapchainResources();
            if (swapchain != VK_NULL_HANDLE) {
                vk.DestroySwapchainKHR(device, swapchain, nullptr);
            }
            swapchain = VK_NULL_HANDLE;
            swapchainImages.clear();
            if (!check(created, "vkCreateSwapchainKHR")) {
                return false;
            }
            swapchain = newSwapchain;
            swapchainExtent = caps.currentExtent;
            LOGI("Swapchain %ux%u for a %ux%u stream", swapchainExtent.width, swapchainExtent.height, width, height);

            uint32_t count = 0;
            if (!check(vk.GetSwapchainImagesKHR(device, swapchain, &count, nullptr), "swapchain image count") || count == 0) {
                renderFailed = true;
                return false;
            }
            swapchainImages.resize(count);
            if (!check(vk.GetSwapchainImagesKHR(device, swapchain, &count, swapchainImages.data()), "swapchain images") || count == 0) {
                // Failed or incomplete enumeration cannot be indexed by acquired image IDs.
                swapchainImages.clear();
                renderFailed = true;
                return false;
            }
            swapchainImages.resize(count);
            if (renderPass != VK_NULL_HANDLE && !createSwapchainResources()) {
                // A view, framebuffer or semaphore failed part-way: framebuffers[] and
                // renderDone[] are shorter than swapchainImages, and the next acquire
                // would index past them. Tear the partial set down and latch.
                destroySwapchainResources();
                renderFailed = true;
                return false;
            }
            return true;
        }

        bool createSwapchainResources() {
            for (auto image : swapchainImages) {
                VkImageViewCreateInfo viewInfo = {VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
                viewInfo.image = image;
                viewInfo.viewType = VK_IMAGE_VIEW_TYPE_2D;
                viewInfo.format = swapchainFormat;
                viewInfo.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
                VkImageView view;
                if (!check(vk.CreateImageView(device, &viewInfo, nullptr, &view), "swapchain view")) {
                    return false;
                }
                swapchainViews.push_back(view);

                VkFramebufferCreateInfo fbInfo = {VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO};
                fbInfo.renderPass = renderPass;
                fbInfo.attachmentCount = 1;
                fbInfo.pAttachments = &view;
                fbInfo.width = swapchainExtent.width;
                fbInfo.height = swapchainExtent.height;
                fbInfo.layers = 1;
                VkFramebuffer framebuffer;
                if (!check(vk.CreateFramebuffer(device, &fbInfo, nullptr, &framebuffer), "vkCreateFramebuffer")) {
                    return false;
                }
                framebuffers.push_back(framebuffer);

                // Per image, so a present never waits on a semaphore a later submit re-signals.
                VkSemaphoreCreateInfo semInfo = {VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
                VkSemaphore semaphore;
                if (!check(vk.CreateSemaphore(device, &semInfo, nullptr, &semaphore), "vkCreateSemaphore")) {
                    return false;
                }
                renderDone.push_back(semaphore);
            }
            return true;
        }

        void destroySwapchainResources() {
            for (auto framebuffer : framebuffers) {
                vk.DestroyFramebuffer(device, framebuffer, nullptr);
            }
            for (auto view : swapchainViews) {
                vk.DestroyImageView(device, view, nullptr);
            }
            for (auto semaphore : renderDone) {
                vk.DestroySemaphore(device, semaphore, nullptr);
            }
            framebuffers.clear();
            swapchainViews.clear();
            renderDone.clear();
        }

        // Checks at most every SIZE_CHECK_INTERVAL_US whether the surface extent differs
        // from the swapchain's.
        bool surfaceSizeChanged(uint64_t now) {
            constexpr uint64_t SIZE_CHECK_INTERVAL_US = 250'000;
            if (now - lastSizeCheckUs < SIZE_CHECK_INTERVAL_US) {
                return false;
            }
            lastSizeCheckUs = now;
            VkSurfaceCapabilitiesKHR caps;
            if (vk.GetPhysicalDeviceSurfaceCapabilitiesKHR(physicalDevice, surface, &caps) != VK_SUCCESS) {
                return false;
            }
            return caps.currentExtent.width != swapchainExtent.width ||
                   caps.currentExtent.height != swapchainExtent.height;
        }

        bool recreateSwapchain() {
            if (!check(vk.DeviceWaitIdle(device), "vkDeviceWaitIdle(recreate)")) {
                renderFailed = true;
                return false;
            }
            // A surface that momentarily reports a 0 extent makes createSwapchain bail
            // before vkCreateSwapchainKHR, and an image acquired for this frame then
            // stays held. Retry on the next frame rather than waiting for another
            // OUT_OF_DATE, which never comes once every image is held.
            swapchainStale = !createSwapchain() && !renderFailed;
            return !swapchainStale && !renderFailed;
        }

        VkShaderModule createShader(const uint32_t *code, size_t size) {
            VkShaderModuleCreateInfo info = {VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
            info.codeSize = size;
            info.pCode = code;
            VkShaderModule module = VK_NULL_HANDLE;
            check(vk.CreateShaderModule(device, &info, nullptr, &module), "vkCreateShaderModule");
            return module;
        }

        bool createPipeline() {
            VkAttachmentDescription attachment = {};
            attachment.format = swapchainFormat;
            attachment.samples = VK_SAMPLE_COUNT_1_BIT;
            attachment.loadOp = VK_ATTACHMENT_LOAD_OP_CLEAR;  // Black letterbox bars.
            attachment.storeOp = VK_ATTACHMENT_STORE_OP_STORE;
            attachment.stencilLoadOp = VK_ATTACHMENT_LOAD_OP_DONT_CARE;
            attachment.stencilStoreOp = VK_ATTACHMENT_STORE_OP_DONT_CARE;
            attachment.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
            attachment.finalLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;
            VkAttachmentReference colorRef = {0, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
            VkSubpassDescription subpass = {};
            subpass.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS;
            subpass.colorAttachmentCount = 1;
            subpass.pColorAttachments = &colorRef;
            // Order the layout transition after the acquire semaphore wait.
            VkSubpassDependency dependency = {};
            dependency.srcSubpass = VK_SUBPASS_EXTERNAL;
            dependency.dstSubpass = 0;
            dependency.srcStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
            dependency.dstStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
            dependency.dstAccessMask = VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT;
            VkRenderPassCreateInfo rpInfo = {VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO};
            rpInfo.attachmentCount = 1;
            rpInfo.pAttachments = &attachment;
            rpInfo.subpassCount = 1;
            rpInfo.pSubpasses = &subpass;
            rpInfo.dependencyCount = 1;
            rpInfo.pDependencies = &dependency;
            if (!check(vk.CreateRenderPass(device, &rpInfo, nullptr, &renderPass), "vkCreateRenderPass")) {
                return false;
            }

            VkSamplerCreateInfo samplerInfo = {VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO};
            samplerInfo.magFilter = VK_FILTER_LINEAR;
            samplerInfo.minFilter = VK_FILTER_LINEAR;
            samplerInfo.mipmapMode = VK_SAMPLER_MIPMAP_MODE_NEAREST;
            samplerInfo.addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
            samplerInfo.addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
            samplerInfo.addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
            samplerInfo.maxLod = 0.0f;
            if (!check(vk.CreateSampler(device, &samplerInfo, nullptr, &sampler), "vkCreateSampler")) {
                return false;
            }

            VkDescriptorSetLayoutBinding bindings[3] = {};
            for (uint32_t i = 0; i < 3; ++i) {
                bindings[i].binding = i;
                bindings[i].descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER;
                bindings[i].descriptorCount = 1;
                bindings[i].stageFlags = VK_SHADER_STAGE_FRAGMENT_BIT;
            }
            VkDescriptorSetLayoutCreateInfo layoutInfo = {VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
            layoutInfo.bindingCount = 3;
            layoutInfo.pBindings = bindings;
            if (!check(vk.CreateDescriptorSetLayout(device, &layoutInfo, nullptr, &setLayout), "vkCreateDescriptorSetLayout")) {
                return false;
            }
            VkPushConstantRange pushRange = {VK_SHADER_STAGE_FRAGMENT_BIT, 0, sizeof(CscParams)};
            VkPipelineLayoutCreateInfo plInfo = {VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
            plInfo.setLayoutCount = 1;
            plInfo.pSetLayouts = &setLayout;
            plInfo.pushConstantRangeCount = 1;
            plInfo.pPushConstantRanges = &pushRange;
            if (!check(vk.CreatePipelineLayout(device, &plInfo, nullptr, &pipelineLayout), "vkCreatePipelineLayout")) {
                return false;
            }

            VkDescriptorPoolSize poolSize = {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 3};
            VkDescriptorPoolCreateInfo poolInfo = {VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
            poolInfo.maxSets = 1;
            poolInfo.poolSizeCount = 1;
            poolInfo.pPoolSizes = &poolSize;
            if (!check(vk.CreateDescriptorPool(device, &poolInfo, nullptr, &descriptorPool), "vkCreateDescriptorPool")) {
                return false;
            }
            VkDescriptorSetAllocateInfo setInfo = {VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
            setInfo.descriptorPool = descriptorPool;
            setInfo.descriptorSetCount = 1;
            setInfo.pSetLayouts = &setLayout;
            if (!check(vk.AllocateDescriptorSets(device, &setInfo, &descriptorSet), "vkAllocateDescriptorSets")) {
                return false;
            }
            // The plane images never change, so the descriptors are written once.
            VkDescriptorImageInfo imageInfos[3];
            VkWriteDescriptorSet writes[3] = {};
            for (uint32_t i = 0; i < 3; ++i) {
                imageInfos[i] = {sampler, planes[i].view, VK_IMAGE_LAYOUT_GENERAL};
                writes[i].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
                writes[i].dstSet = descriptorSet;
                writes[i].dstBinding = i;
                writes[i].descriptorCount = 1;
                writes[i].descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER;
                writes[i].pImageInfo = &imageInfos[i];
            }
            vk.UpdateDescriptorSets(device, 3, writes, 0, nullptr);

            VkShaderModule vert = createShader(fullscreen_vert_spv, sizeof(fullscreen_vert_spv));
            VkShaderModule frag = createShader(planar_csc_frag_spv, sizeof(planar_csc_frag_spv));
            if (vert == VK_NULL_HANDLE || frag == VK_NULL_HANDLE) {
                if (vert != VK_NULL_HANDLE) vk.DestroyShaderModule(device, vert, nullptr);
                if (frag != VK_NULL_HANDLE) vk.DestroyShaderModule(device, frag, nullptr);
                return false;
            }
            VkPipelineShaderStageCreateInfo stages[2] = {};
            stages[0].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
            stages[0].stage = VK_SHADER_STAGE_VERTEX_BIT;
            stages[0].module = vert;
            stages[0].pName = "main";
            stages[1].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
            stages[1].stage = VK_SHADER_STAGE_FRAGMENT_BIT;
            stages[1].module = frag;
            stages[1].pName = "main";

            VkPipelineVertexInputStateCreateInfo vertexInput = {VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
            VkPipelineInputAssemblyStateCreateInfo inputAssembly = {VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO};
            inputAssembly.topology = VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST;
            VkPipelineViewportStateCreateInfo viewportState = {VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO};
            viewportState.viewportCount = 1;
            viewportState.scissorCount = 1;
            VkPipelineRasterizationStateCreateInfo raster = {VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO};
            raster.polygonMode = VK_POLYGON_MODE_FILL;
            raster.cullMode = VK_CULL_MODE_NONE;
            raster.frontFace = VK_FRONT_FACE_COUNTER_CLOCKWISE;
            raster.lineWidth = 1.0f;
            VkPipelineMultisampleStateCreateInfo multisample = {VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO};
            multisample.rasterizationSamples = VK_SAMPLE_COUNT_1_BIT;
            VkPipelineColorBlendAttachmentState blendAttachment = {};
            blendAttachment.colorWriteMask = VK_COLOR_COMPONENT_R_BIT | VK_COLOR_COMPONENT_G_BIT |
                                             VK_COLOR_COMPONENT_B_BIT | VK_COLOR_COMPONENT_A_BIT;
            VkPipelineColorBlendStateCreateInfo blend = {VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO};
            blend.attachmentCount = 1;
            blend.pAttachments = &blendAttachment;
            const VkDynamicState dynamicStates[] = {VK_DYNAMIC_STATE_VIEWPORT, VK_DYNAMIC_STATE_SCISSOR};
            VkPipelineDynamicStateCreateInfo dynamic = {VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO};
            dynamic.dynamicStateCount = 2;
            dynamic.pDynamicStates = dynamicStates;

            VkGraphicsPipelineCreateInfo pipelineInfo = {VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO};
            pipelineInfo.stageCount = 2;
            pipelineInfo.pStages = stages;
            pipelineInfo.pVertexInputState = &vertexInput;
            pipelineInfo.pInputAssemblyState = &inputAssembly;
            pipelineInfo.pViewportState = &viewportState;
            pipelineInfo.pRasterizationState = &raster;
            pipelineInfo.pMultisampleState = &multisample;
            pipelineInfo.pColorBlendState = &blend;
            pipelineInfo.pDynamicState = &dynamic;
            pipelineInfo.layout = pipelineLayout;
            pipelineInfo.renderPass = renderPass;
            const bool ok = check(vk.CreateGraphicsPipelines(device, VK_NULL_HANDLE, 1, &pipelineInfo, nullptr, &pipeline),
                                  "vkCreateGraphicsPipelines");
            vk.DestroyShaderModule(device, vert, nullptr);
            vk.DestroyShaderModule(device, frag, nullptr);
            return ok && createSwapchainResources();
        }

        bool createFrameResources() {
            VkCommandPoolCreateInfo poolInfo = {VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
            poolInfo.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
            poolInfo.queueFamilyIndex = queueFamily;
            if (!check(vk.CreateCommandPool(device, &poolInfo, nullptr, &commandPool), "vkCreateCommandPool")) {
                return false;
            }
            VkCommandBufferAllocateInfo allocInfo = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
            allocInfo.commandPool = commandPool;
            allocInfo.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
            allocInfo.commandBufferCount = 2;
            VkCommandBuffer buffers[2];
            if (!check(vk.AllocateCommandBuffers(device, &allocInfo, buffers), "vkAllocateCommandBuffers")) {
                return false;
            }
            decodeCommandBuffer = buffers[0];
            commandBuffer = buffers[1];
            if (timestampsSupported) {
                VkQueryPoolCreateInfo queryInfo = {VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO};
                queryInfo.queryType = VK_QUERY_TYPE_TIMESTAMP;
                queryInfo.queryCount = QUERY_COUNT;
                if (vk.CreateQueryPool(device, &queryInfo, nullptr, &queryPool) != VK_SUCCESS) {
                    queryPool = VK_NULL_HANDLE;
                }
            }
            LOGI("Present mode %s, GPU timestamps %s", presentModeName(presentMode),
                 queryPool != VK_NULL_HANDLE ? "on" : "off");
            VkFenceCreateInfo fenceInfo = {VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
            fenceInfo.flags = VK_FENCE_CREATE_SIGNALED_BIT;
            VkSemaphoreCreateInfo semInfo = {VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
            return check(vk.CreateFence(device, &fenceInfo, nullptr, &frameFence), "vkCreateFence") &&
                   check(vk.CreateFence(device, &fenceInfo, nullptr, &decodeFence), "vkCreateFence(decode)") &&
                   check(vk.CreateSemaphore(device, &semInfo, nullptr, &acquireSemaphore), "vkCreateSemaphore");
        }

        static uint32_t readLe32(const uint8_t *p) {
            return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 24);
        }

        bool pushFrame(const uint8_t *data, size_t length) {
            if (length < 8) {
                warnFraming("Dropping a frame shorter than any container header");
                return false;
            }
            if (std::memcmp(data, "PYRW", 4) == 0) {
                return pushPyrwFrame(data, length);
            }
            if ((readLe32(data) & 0x80000000u) != 0) {
                return pushRecordFrame(data, length);
            }
            return pushLengthPrefixedFrame(data, length);
        }

        bool pushPyrwFrame(const uint8_t *data, size_t length) {
            if (data[4] != FRAME_VERSION || data[7] != 0) {
                warnFraming("Dropping frame with an unknown PYRW header version");
                return false;
            }
            const size_t packetCount = (size_t(data[5]) << 8) | data[6];
            size_t offset = FRAME_HEADER_SIZE;
            for (size_t i = 0; i < packetCount; ++i) {
                if (length - offset < 4) {
                    return false;
                }
                const uint32_t packetSize = readBe32(data + offset);
                offset += 4;
                if (packetSize == 0 || packetSize > length - offset ||
                    pyrowave_decoder_push_packet(decoder, data + offset, packetSize) != PYROWAVE_SUCCESS) {
                    return false;
                }
                offset += packetSize;
            }
            return packetCount > 0 && offset == length;
        }

        bool pushLengthPrefixedFrame(const uint8_t *data, size_t length) {
            const uint32_t packetCount = readLe32(data);
            size_t offset = 4;
            for (uint32_t i = 0; i < packetCount; ++i) {
                if (length - offset < 4) {
                    warnFraming("Dropping length-prefixed frame: truncated packet length");
                    return false;
                }
                const uint32_t packetSize = readLe32(data + offset);
                offset += 4;
                if (packetSize == 0 || packetSize > length - offset) {
                    warnFraming("Dropping length-prefixed frame: packet runs past the frame");
                    return false;
                }
                if (pyrowave_decoder_push_packet(decoder, data + offset, packetSize) != PYROWAVE_SUCCESS) {
                    return false;
                }
                offset += packetSize;
            }
            return packetCount > 0 && offset == length;
        }

        // Record framing: walk the 8-byte record headers, drop padding records,
        // and hand the remaining records to the decoder in one piece (it parses
        // consecutive headers itself).
        bool pushRecordFrame(const uint8_t *data, size_t length) {
            // Records are forwarded verbatim and only padding records are dropped, so
            // until the first padding record the frame can be pushed in place: the copy
            // into recordScratch starts lazily and a padding-free frame costs no memcpy.
            recordScratch.clear();
            size_t offset = 0;
            bool sawSequenceHeader = false;
            bool sawPadding = false;
            while (length - offset >= 8) {
                const uint32_t word0 = readLe32(data + offset);
                if (word0 == PADDING_MAGIC) {
                    const size_t zeroWords = readLe32(data + offset + 4);
                    // Check before multiplying: size_t is 32-bit on armeabi-v7a,
                    // where a malicious padding count could wrap to a zero stride.
                    if (zeroWords > (length - offset - 8) / 4) {
                        warnFraming("Dropping record frame: padding runs past the frame");
                        return false;
                    }
                    const size_t recordSize = 8 + zeroWords * 4;
                    if (!sawPadding) {
                        sawPadding = true;
                        recordScratch.assign(data, data + offset);
                    }
                    offset += recordSize;
                    continue;
                }
                size_t recordSize;
                if ((word0 & 0x80000000u) != 0) {
                    // Sequence header: two words, must come first and only once.
                    if (sawSequenceHeader) {
                        warnFraming("Dropping record frame: second sequence header");
                        return false;
                    }
                    sawSequenceHeader = true;
                    recordSize = 8;
                } else {
                    if (!sawSequenceHeader) {
                        warnFraming("Dropping record frame: block before the sequence header");
                        return false;
                    }
                    // payload_words (12 bits above the 16-bit ballot) counts the header too.
                    const size_t payloadWords = (word0 >> 16) & 0xFFFu;
                    if (payloadWords < 2) {
                        warnFraming("Dropping record frame: block shorter than its header");
                        return false;
                    }
                    recordSize = payloadWords * 4;
                }
                if (recordSize > length - offset) {
                    warnFraming("Dropping record frame: record runs past the frame");
                    return false;
                }
                if (sawPadding) {
                    recordScratch.insert(recordScratch.end(), data + offset, data + offset + recordSize);
                }
                offset += recordSize;
            }
            if (offset != length) {
                warnFraming("Dropping record frame: trailing bytes");
                return false;
            }
            const uint8_t *packet = sawPadding ? recordScratch.data() : data;
            const size_t packetSize = sawPadding ? recordScratch.size() : length;
            return sawSequenceHeader && packetSize != 0 &&
                   pyrowave_decoder_push_packet(decoder, packet, packetSize) == PYROWAVE_SUCCESS;
        }

        // Record framing with packet boundaries (ported from moonlight-qt's
        // PyroWaveFraming): walks the records, drops padding and any record that lost a
        // byte with its packet, and validates every record that reaches the decoder: a
        // block record shorter than its header or running past the frame, a sequence
        // header for another size or chroma mode, an out-of-range block index or a block
        // count that differs from the announced one rejects the whole frame.
        //
        // The host sends the sequence header, the coarsest wavelet level, then the finer
        // levels: first their oversized records (too large to share a packet with a
        // padding record), then the rest packed so that none crosses a packet boundary.
        // When a record header itself was lost, the walk resumes at the next received
        // packet that the host flagged as starting with a record. Without flags, it
        // resumes at the next received packet once a finer record of ordinary size shows
        // the oversized ones are behind; before that, the rest of the frame is lost.
        //
        // A partial frame is only worth decoding if every coarsest-level block arrived.
        // The host announces how many leading packets hold them (criticalPackets); hosts
        // that do not still send them first, so they are known intact when no loss
        // precedes the first finer block.
        bool parseRecordFrame(const uint8_t *data, size_t length, const std::vector<PacketSegment> &packets,
                              size_t criticalPackets, RecordFrame &frame) {
            frame.reset();
            if (length < RECORD_HEADER_SIZE || (length % 4) != 0) {
                warnFraming("Dropping record frame: not word aligned");
                return false;
            }
            size_t tiled = 0;
            for (const auto &packet : packets) {
                if (packet.offset != tiled || packet.size == 0) {
                    warnFraming("Dropping record frame: packet map does not tile the frame");
                    return false;
                }
                tiled += packet.size;
            }
            if (tiled != length) {
                warnFraming("Dropping record frame: packet map does not tile the frame");
                return false;
            }

            const PacketMap segments(packets);
            // The first packet carries the sequence header; without it nothing decodes
            if (segments.lost(0, RECORD_HEADER_SIZE)) {
                warnFraming("Dropping record frame: its first packet was lost");
                return false;
            }

            const uint32_t maxBlocks = maxBlockCount(int(width), int(height), chroma444);
            const uint32_t coarseBlocks = coarseBlockCount(int(width), int(height));
            // With the count announced, the coarsest level is intact exactly when its
            // packets are; parity has usually repaired them already.
            const bool coarseLevelKnown = criticalPackets != 0;
            if (coarseLevelKnown) {
                const size_t count = std::min(criticalPackets, packets.size());
                for (size_t i = 0; i < count; i++) {
                    if (packets[i].lost) {
                        frame.coarseLevelIntact = false;
                    }
                }
            }

            const size_t payloadSize = segments.payloadSize();
            const bool flagged = segments.recordStartsFlagged();
            size_t pos = 0;
            size_t spanStart = 0;
            uint32_t sequence = 0;
            // Every later packet starts with a record
            bool aligned = false;
            // Every coarsest-level block has been passed
            bool pastCoarseLevel = false;

            auto skipTo = [&](size_t next) {
                if (pos > spanStart) {
                    frame.spans.push_back({spanStart, pos - spanStart});
                }
                pos = spanStart = next;
            };
            auto noteLoss = [&]() {
                frame.partial = true;
                if (!pastCoarseLevel && !coarseLevelKnown) {
                    frame.coarseLevelIntact = false;
                }
            };

            while (pos < length) {
                if (segments.lost(pos, std::min(pos + RECORD_HEADER_SIZE, length))) {
                    noteLoss();
                    skipTo(flagged || aligned ? std::min(segments.nextReceivedStart(pos, flagged), length) : length);
                    continue;
                }
                if (length - pos < RECORD_HEADER_SIZE) {
                    warnFraming("Dropping record frame: trailing bytes shorter than a record header");
                    return false;
                }

                const uint32_t word0 = readLe32(data + pos);
                const uint32_t word1 = readLe32(data + pos + 4);

                if (word0 == PADDING_MAGIC) {
                    // Check before multiplying: size_t is 32-bit on armeabi-v7a.
                    if (size_t(word1) > (length - pos - RECORD_HEADER_SIZE) / 4) {
                        warnFraming("Dropping record frame: padding runs past the frame");
                        return false;
                    }
                    const size_t padBytes = RECORD_HEADER_SIZE + size_t(word1) * 4;
                    frame.paddingBytes += uint32_t(padBytes);
                    skipTo(pos + padBytes);
                    continue;
                }
                if (word0 == COMPRESSED_DETAIL_MAGIC) {
                    warnFraming("Dropping record frame: compressed detail was never negotiated");
                    return false;
                }

                if ((word0 & 0x80000000u) != 0) {
                    // BitstreamSequenceHeader: two words, first and only once
                    if (frame.sequenceHeaderSeen) {
                        warnFraming("Dropping record frame: second sequence header");
                        return false;
                    }
                    const int headerWidth = int(word0 & 0x3FFF) + 1;
                    const int headerHeight = int((word0 >> 14) & 0x3FFF) + 1;
                    const uint32_t totalBlocks = word1 & 0xFFFFFF;
                    const uint32_t code = (word1 >> 24) & 0x3;
                    const bool headerChroma444 = ((word1 >> 26) & 0x1) != 0;
                    if (code != 0) {
                        // Code 1 is the "keep previous coefficients" frame, which
                        // upstream PyroWave cannot decode.
                        warnFraming("Dropping record frame: unsupported sequence header code");
                        return false;
                    }
                    if (headerWidth != int(width) || headerHeight != int(height)) {
                        warnFraming("Dropping record frame: sequence header size differs from the stream");
                        return false;
                    }
                    if (headerChroma444 != chroma444) {
                        warnFraming("Dropping record frame: sequence header chroma subsampling differs from the stream");
                        return false;
                    }
                    if (totalBlocks > maxBlocks) {
                        warnFraming("Dropping record frame: sequence header announces more blocks than the frame can hold");
                        return false;
                    }
                    frame.sequenceHeaderSeen = true;
                    frame.announcedBlocks = totalBlocks;
                    sequence = (word0 >> 28) & 0x7;
                    pos += RECORD_HEADER_SIZE;
                    continue;
                }

                // BitstreamHeader: payload_words (12 bits above the 16-bit ballot) counts
                // the header too.
                const uint32_t payloadWords = (word0 >> 16) & 0xFFF;
                const uint32_t blockIndex = word1 >> 8;
                if (!frame.sequenceHeaderSeen) {
                    warnFraming("Dropping record frame: block before the sequence header");
                    return false;
                }
                if (((word0 >> 28) & 0x7) != sequence) {
                    warnFraming("Dropping record frame: block record from another frame");
                    return false;
                }
                if (payloadWords < 2) {
                    warnFraming("Dropping record frame: block shorter than its header");
                    return false;
                }
                if (size_t(payloadWords) * 4 > length - pos) {
                    warnFraming("Dropping record frame: record runs past the frame");
                    return false;
                }
                if (blockIndex >= maxBlocks) {
                    warnFraming("Dropping record frame: block index out of range");
                    return false;
                }

                // The whole coarsest level precedes the first finer block
                if (blockIndex >= coarseBlocks) {
                    pastCoarseLevel = true;
                }

                const size_t end = pos + size_t(payloadWords) * 4;
                if (segments.lost(pos, end)) {
                    // Only a record that spans packets can lose its payload but not its header
                    noteLoss();
                    aligned = false;
                    skipTo(end);
                    continue;
                }

                // Only the finer levels' ordinary records are packed so that none crosses
                // a packet boundary; their oversized ones come first.
                const bool ordinary = end - pos + RECORD_HEADER_SIZE <= payloadSize;
                aligned = segments.anyLost() && ordinary && blockIndex >= coarseBlocks &&
                          segments.withinOnePacket(pos, end);
                frame.blockRecords++;
                pos = end;
            }
            skipTo(pos);

            if (!frame.sequenceHeaderSeen) {
                warnFraming("Dropping record frame: no sequence header");
                return false;
            }
            // A partial frame is decoded if the decoder finds enough of it intact
            if (!frame.partial && frame.blockRecords != frame.announcedBlocks) {
                warnFraming("Dropping record frame: block count differs from the sequence header");
                return false;
            }
            return true;
        }

        // Hands the surviving records to the decoder in one piece, exactly as
        // pushRecordFrame does for a whole frame: in place when nothing was removed
        // between them, otherwise gathered into recordScratch.
        bool pushRecordSpans(const uint8_t *data, const RecordFrame &frame) {
            if (frame.spans.empty()) {
                return false;
            }
            if (frame.spans.size() == 1) {
                return pyrowave_decoder_push_packet(decoder, data + frame.spans[0].offset, frame.spans[0].size) ==
                       PYROWAVE_SUCCESS;
            }
            recordScratch.clear();
            for (const auto &span : frame.spans) {
                recordScratch.insert(recordScratch.end(), data + span.offset, data + span.offset + span.size);
            }
            return pyrowave_decoder_push_packet(decoder, recordScratch.data(), recordScratch.size()) == PYROWAVE_SUCCESS;
        }

        // Packet loss is routine on a saturated link; log the first lossy frame and
        // then one in LOSSY_FRAME_LOG_INTERVAL.
        void noteLossyFrame(const std::vector<PacketSegment> &packets, const char *outcome) {
            if (lossyFrames % LOSSY_FRAME_LOG_INTERVAL == 0) {
                size_t lost = 0;
                for (const auto &packet : packets) {
                    lost += packet.lost;
                }
                LOGW("Frame lost %zu of %zu packets, %s (%u lossy frames so far)", lost, packets.size(), outcome,
                     unsigned(lossyFrames + 1));
            }
            lossyFrames++;
        }

        // Framing problems repeat every frame; log the first few and then one per second.
        void warnFraming(const char *message) {
            const uint64_t now = nowUs();
            if (framingWarnings < 5 || now - lastFramingWarningUs >= 1'000'000) {
                LOGW("%s", message);
                lastFramingWarningUs = now;
            }
            framingWarnings++;
        }

        std::vector<uint8_t> recordScratch;
        RecordFrame recordFrame;
        uint32_t lossyFrames = 0;
        uint32_t framingWarnings = 0;
        uint64_t lastFramingWarningUs = 0;

        // Where the decoder writes the planes: compute storage writes, or colour
        // attachment writes for the fragment path.
        VkPipelineStageFlags decodeWriteStage() const {
            return fragmentPath ? VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT : VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT;
        }

        VkAccessFlags decodeWriteAccess() const {
            return fragmentPath ? VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT : VK_ACCESS_SHADER_WRITE_BIT;
        }

        void planeBarrier(VkCommandBuffer cmd, VkPipelineStageFlags srcStage, VkAccessFlags srcAccess, VkPipelineStageFlags dstStage,
                          VkAccessFlags dstAccess, VkImageLayout oldLayout) {
            VkImageMemoryBarrier barriers[3] = {};
            for (int i = 0; i < 3; ++i) {
                barriers[i].sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER;
                barriers[i].srcAccessMask = srcAccess;
                barriers[i].dstAccessMask = dstAccess;
                barriers[i].oldLayout = oldLayout;
                barriers[i].newLayout = VK_IMAGE_LAYOUT_GENERAL;
                barriers[i].srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
                barriers[i].dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
                barriers[i].image = planes[i].image;
                barriers[i].subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
            }
            vk.CmdPipelineBarrier(cmd, srcStage, dstStage, 0, 0, nullptr, 0, nullptr, 3, barriers);
        }

        // A draw that fails after vkAcquireNextImageKHR succeeded leaves the acquire
        // semaphore with a pending signal, the image never presented and (after
        // vkResetFences) the frame fence unsignalled; the next frame would acquire
        // with a busy semaphore and wait 2 s on a fence nobody signals. Consume the
        // pending signal with an empty submission, then start over with a signalled
        // fence and a fresh swapchain (which releases the image).
        bool restoreUnsubmittedFence(VkFence &fence) {
            if (fence != VK_NULL_HANDLE) {
                vk.DestroyFence(device, fence, nullptr);
                fence = VK_NULL_HANDLE;
            }
            VkFenceCreateInfo info = {VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
            info.flags = VK_FENCE_CREATE_SIGNALED_BIT;
            if (!check(vk.CreateFence(device, &info, nullptr, &fence), "vkCreateFence(recovery)")) {
                renderFailed = true;
                return false;
            }
            return true;
        }

        bool recoverAfterAcquire() {
            const VkPipelineStageFlags waitStage = VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT;
            VkSubmitInfo drain = {VK_STRUCTURE_TYPE_SUBMIT_INFO};
            drain.waitSemaphoreCount = 1;
            drain.pWaitSemaphores = &acquireSemaphore;
            drain.pWaitDstStageMask = &waitStage;
            if (!check(vk.QueueSubmit(queue, 1, &drain, VK_NULL_HANDLE), "vkQueueSubmit(acquire drain)") ||
                    !check(vk.DeviceWaitIdle(device), "vkDeviceWaitIdle(acquire drain)")) {
                // The semaphore may still be signalled/in use. Do not reuse it or
                // destroy resources under an uncompleted submission.
                renderFailed = true;
                return false;
            }
            if (!restoreUnsubmittedFence(frameFence)) {
                return false;
            }
            queriesPending = false;
            return recreateSwapchain();
        }

        bool present() {
            if (renderFailed) {
                return false;
            }
            if (swapchainStale && !recreateSwapchain()) {
                return false;
            }
            const uint64_t frameStart = nowUs();

            // A display acquire can time out after decode was submitted, without a
            // draw to signal frameFence. Wait for decode independently before reusing
            // its command buffer, query pool, or output planes.
            const VkFence fences[] = {frameFence, decodeFence};
            if (!check(vk.WaitForFences(device, 2, fences, VK_TRUE, FENCE_TIMEOUT_NS), "frame fences")) {
                return false;
            }
            const uint64_t afterFence = nowUs();
            readTimestamps();

            // Decode first, without waiting for the display, so the GPU starts on the
            // frame immediately. The draw below is ordered after it on the same queue.
            if (!check(vk.ResetCommandBuffer(decodeCommandBuffer, 0), "vkResetCommandBuffer(decode)")) {
                return false;
            }
            VkCommandBufferBeginInfo beginInfo = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
            beginInfo.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
            if (!check(vk.BeginCommandBuffer(decodeCommandBuffer, &beginInfo), "vkBeginCommandBuffer(decode)")) {
                return false;
            }
            if (queryPool != VK_NULL_HANDLE) {
                vk.CmdResetQueryPool(decodeCommandBuffer, queryPool, 0, QUERY_COUNT);
                vk.CmdWriteTimestamp(decodeCommandBuffer, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, queryPool, 0);
            }
            planeBarrier(decodeCommandBuffer, VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT, 0, decodeWriteStage(),
                         decodeWriteAccess(), planesInitialized ? VK_IMAGE_LAYOUT_GENERAL : VK_IMAGE_LAYOUT_UNDEFINED);

            pyrowave_gpu_buffers buffers = {};
            for (int i = 0; i < 3; ++i) {
                auto &view = buffers.planes[i];
                view.image = planes[i].image;
                view.width = planes[i].width;
                view.height = planes[i].height;
                view.image_format = planeFormat();
                view.view_format = planeFormat();
                view.aspect = VK_IMAGE_ASPECT_COLOR_BIT;
                view.swizzle = VK_COMPONENT_SWIZZLE_IDENTITY;
                view.layout = VK_IMAGE_LAYOUT_GENERAL;
            }
            pyrowave_device_set_command_buffer(pyroDevice, decodeCommandBuffer);
            const auto decoded = pyrowave_decoder_decode_gpu_buffer(decoder, nullptr, nullptr, &buffers);
            pyrowave_device_set_command_buffer(pyroDevice, VK_NULL_HANDLE);
            if (decoded != PYROWAVE_SUCCESS) {
                LOGE("pyrowave_decoder_decode_gpu_buffer failed: %d", decoded);
                vk.EndCommandBuffer(decodeCommandBuffer);
                return false;
            }
            if (queryPool != VK_NULL_HANDLE) {
                vk.CmdWriteTimestamp(decodeCommandBuffer, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queryPool, 1);
            }
            if (!check(vk.EndCommandBuffer(decodeCommandBuffer), "vkEndCommandBuffer(decode)")) {
                return false;
            }
            VkSubmitInfo decodeSubmit = {VK_STRUCTURE_TYPE_SUBMIT_INFO};
            decodeSubmit.commandBufferCount = 1;
            decodeSubmit.pCommandBuffers = &decodeCommandBuffer;
            if (!check(vk.ResetFences(device, 1, &decodeFence), "vkResetFences(decode)")) {
                renderFailed = true;
                return false;
            }
            const auto decodeResult = vk.QueueSubmit(queue, 1, &decodeSubmit, decodeFence);
            if (!check(decodeResult, "vkQueueSubmit(decode)")) {
                // OOM leaves synchronization and resource state unchanged. The reset
                // fence has no submission to signal it, so restore its initial state.
                // Device loss does not provide that guarantee: fail without reuse.
                if (decodeResult == VK_ERROR_OUT_OF_HOST_MEMORY || decodeResult == VK_ERROR_OUT_OF_DEVICE_MEMORY) {
                    restoreUnsubmittedFence(decodeFence);
                } else {
                    renderFailed = true;
                }
                return false;
            }
            planesInitialized = true;

            uint32_t imageIndex = 0;
            const uint64_t beforeAcquire = nowUs();
            auto acquired = vk.AcquireNextImageKHR(device, swapchain, ACQUIRE_TIMEOUT_NS, acquireSemaphore,
                                                   VK_NULL_HANDLE, &imageIndex);
            const uint64_t afterAcquire = nowUs();
            if (acquired == VK_ERROR_OUT_OF_DATE_KHR) {
                return recreateSwapchain();
            }
            if (acquired == VK_TIMEOUT || acquired == VK_NOT_READY) {
                return true;  // Skip presenting this frame; the next one replaces it anyway.
            }
            if (acquired != VK_SUCCESS && acquired != VK_SUBOPTIMAL_KHR) {
                return check(acquired, "vkAcquireNextImageKHR");
            }

            if (!check(vk.ResetCommandBuffer(commandBuffer, 0), "vkResetCommandBuffer(draw)") ||
                    !check(vk.BeginCommandBuffer(commandBuffer, &beginInfo), "vkBeginCommandBuffer(draw)")) {
                return recoverAfterAcquire();
            }
            // Barriers order against all earlier work on the queue, which covers the
            // decode submitted above.
            planeBarrier(commandBuffer, decodeWriteStage(), decodeWriteAccess(),
                         VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT, VK_IMAGE_LAYOUT_GENERAL);

            VkClearValue clear = {};
            clear.color = {{0.0f, 0.0f, 0.0f, 1.0f}};
            VkRenderPassBeginInfo rpBegin = {VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO};
            rpBegin.renderPass = renderPass;
            rpBegin.framebuffer = framebuffers[imageIndex];
            rpBegin.renderArea = {{0, 0}, swapchainExtent};
            rpBegin.clearValueCount = 1;
            rpBegin.pClearValues = &clear;
            vk.CmdBeginRenderPass(commandBuffer, &rpBegin, VK_SUBPASS_CONTENTS_INLINE);

            // Fit the stream into the surface, preserving its aspect ratio.
            const float scale = std::min(float(swapchainExtent.width) / float(width),
                                         float(swapchainExtent.height) / float(height));
            VkViewport viewport = {};
            viewport.width = float(width) * scale;
            viewport.height = float(height) * scale;
            viewport.x = (float(swapchainExtent.width) - viewport.width) / 2.0f;
            viewport.y = (float(swapchainExtent.height) - viewport.height) / 2.0f;
            viewport.maxDepth = 1.0f;
            VkRect2D scissor = {{0, 0}, swapchainExtent};
            vk.CmdSetViewport(commandBuffer, 0, 1, &viewport);
            vk.CmdSetScissor(commandBuffer, 0, 1, &scissor);
            vk.CmdBindPipeline(commandBuffer, VK_PIPELINE_BIND_POINT_GRAPHICS, pipeline);
            vk.CmdBindDescriptorSets(commandBuffer, VK_PIPELINE_BIND_POINT_GRAPHICS, pipelineLayout, 0, 1,
                                     &descriptorSet, 0, nullptr);
            const CscParams csc = cscParams();
            vk.CmdPushConstants(commandBuffer, pipelineLayout, VK_SHADER_STAGE_FRAGMENT_BIT, 0, sizeof(csc), &csc);
            vk.CmdDraw(commandBuffer, 3, 1, 0, 0);
            vk.CmdEndRenderPass(commandBuffer);
            if (queryPool != VK_NULL_HANDLE) {
                vk.CmdWriteTimestamp(commandBuffer, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, queryPool, 2);
            }
            if (!check(vk.EndCommandBuffer(commandBuffer), "vkEndCommandBuffer")) {
                return recoverAfterAcquire();
            }

            const VkPipelineStageFlags waitStage = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
            VkSubmitInfo submitInfo = {VK_STRUCTURE_TYPE_SUBMIT_INFO};
            submitInfo.waitSemaphoreCount = 1;
            submitInfo.pWaitSemaphores = &acquireSemaphore;
            submitInfo.pWaitDstStageMask = &waitStage;
            submitInfo.commandBufferCount = 1;
            submitInfo.pCommandBuffers = &commandBuffer;
            submitInfo.signalSemaphoreCount = 1;
            submitInfo.pSignalSemaphores = &renderDone[imageIndex];
            if (!check(vk.ResetFences(device, 1, &frameFence), "vkResetFences(draw)")) {
                renderFailed = true;
                return false;
            }
            const auto drawResult = vk.QueueSubmit(queue, 1, &submitInfo, frameFence);
            if (!check(drawResult, "vkQueueSubmit")) {
                if (drawResult != VK_ERROR_OUT_OF_HOST_MEMORY && drawResult != VK_ERROR_OUT_OF_DEVICE_MEMORY) {
                    renderFailed = true;
                    return false;
                }
                return recoverAfterAcquire();
            }
            queriesPending = queryPool != VK_NULL_HANDLE;

            VkPresentInfoKHR presentInfo = {VK_STRUCTURE_TYPE_PRESENT_INFO_KHR};
            presentInfo.waitSemaphoreCount = 1;
            presentInfo.pWaitSemaphores = &renderDone[imageIndex];
            presentInfo.swapchainCount = 1;
            presentInfo.pSwapchains = &swapchain;
            presentInfo.pImageIndices = &imageIndex;
            const auto presented = vk.QueuePresentKHR(queue, &presentInfo);
            framePresented = presented == VK_SUCCESS || presented == VK_SUBOPTIMAL_KHR;
            const uint64_t frameEnd = nowUs();

            stats.frames++;
            stats.fenceWaitUs += afterFence - frameStart;
            stats.acquireWaitUs += afterAcquire - beforeAcquire;
            stats.presentUs += frameEnd - afterAcquire;
            logStatsIfDue(frameEnd);

            if (presented == VK_ERROR_OUT_OF_DATE_KHR) {
                return recreateSwapchain();
            }
            // SUBOPTIMAL is reported on every present while the display is rotated, because
            // the swapchain leaves rotation to the compositor (IDENTITY pre-transform). Only
            // a changed surface size needs a new swapchain; recreating per frame stalls the GPU.
            if ((presented == VK_SUBOPTIMAL_KHR || acquired == VK_SUBOPTIMAL_KHR) && surfaceSizeChanged(frameEnd)) {
                return recreateSwapchain();
            }
            return presented == VK_SUBOPTIMAL_KHR || check(presented, "vkQueuePresentKHR");
        }

        // Range, matrix and transfer handling for this frame. The host always gets limited
        // range from this client (Game.java requests it), at 8 or 10 bits; the Y'CbCr matrix is
        // BT.2020 NCL for HDR10 and BT.709 otherwise (the host's SDR matrix for 10-bit SDR).
        CscParams cscParams() const {
            CscParams c = {};
            const float maxCode = tenBit ? 1023.0f : 255.0f;
            const float lumaRange = tenBit ? 876.0f : 219.0f;
            const float chromaRange = tenBit ? 896.0f : 224.0f;
            c.yScale = maxCode / lumaRange;
            c.yOffset = (tenBit ? 64.0f : 16.0f) / maxCode;
            c.cScale = maxCode / chromaRange;
            c.cOffset = (tenBit ? 512.0f : 128.0f) / maxCode;
            const bool pq = tenBit && contentPq.load();
            c.matrix = pq ? 1 : 0;
            c.contentPq = pq ? 1 : 0;
            c.outputPq = outputPq ? 1 : 0;
            c.peakNits = peakNitsAtomic.load();
            c.sdrWhiteNits = SDR_WHITE_NITS;
            return c;
        }

        void destroy() {
            if (device != VK_NULL_HANDLE) {
                vk.DeviceWaitIdle(device);
            }
            // PyroWave objects before the VkDevice they borrow.
            if (decoder != nullptr) {
                pyrowave_decoder_destroy(decoder);
                decoder = nullptr;
            }
            if (pyroDevice != nullptr) {
                pyrowave_device_destroy(pyroDevice);
                pyroDevice = nullptr;
            }
            if (device != VK_NULL_HANDLE) {
                destroySwapchainResources();
                if (swapchain != VK_NULL_HANDLE) vk.DestroySwapchainKHR(device, swapchain, nullptr);
                if (acquireSemaphore != VK_NULL_HANDLE) vk.DestroySemaphore(device, acquireSemaphore, nullptr);
                if (frameFence != VK_NULL_HANDLE) vk.DestroyFence(device, frameFence, nullptr);
                if (decodeFence != VK_NULL_HANDLE) vk.DestroyFence(device, decodeFence, nullptr);
                if (queryPool != VK_NULL_HANDLE) vk.DestroyQueryPool(device, queryPool, nullptr);
                if (commandPool != VK_NULL_HANDLE) vk.DestroyCommandPool(device, commandPool, nullptr);
                if (pipeline != VK_NULL_HANDLE) vk.DestroyPipeline(device, pipeline, nullptr);
                if (descriptorPool != VK_NULL_HANDLE) vk.DestroyDescriptorPool(device, descriptorPool, nullptr);
                if (pipelineLayout != VK_NULL_HANDLE) vk.DestroyPipelineLayout(device, pipelineLayout, nullptr);
                if (setLayout != VK_NULL_HANDLE) vk.DestroyDescriptorSetLayout(device, setLayout, nullptr);
                if (sampler != VK_NULL_HANDLE) vk.DestroySampler(device, sampler, nullptr);
                if (renderPass != VK_NULL_HANDLE) vk.DestroyRenderPass(device, renderPass, nullptr);
                for (auto &plane : planes) {
                    if (plane.view != VK_NULL_HANDLE) vk.DestroyImageView(device, plane.view, nullptr);
                    if (plane.image != VK_NULL_HANDLE) vk.DestroyImage(device, plane.image, nullptr);
                    if (plane.memory != VK_NULL_HANDLE) vk.FreeMemory(device, plane.memory, nullptr);
                }
                vk.DestroyDevice(device, nullptr);
                device = VK_NULL_HANDLE;
            }
            if (instance != VK_NULL_HANDLE) {
                if (surface != VK_NULL_HANDLE) vk.DestroySurfaceKHR(instance, surface, nullptr);
                vk.DestroyInstance(instance, nullptr);
                instance = VK_NULL_HANDLE;
            }
            if (window != nullptr) {
                ANativeWindow_release(window);
                window = nullptr;
            }
        }

        VulkanLoader vk;
        ANativeWindow *window = nullptr;
        uint32_t width = 0;
        uint32_t height = 0;
        bool chroma444 = false;
        bool tenBit = false;
        bool wantHdrSwapchain = false;
        bool outputPq = false;
        std::atomic<bool> contentPq {false};
        std::atomic<float> peakNitsAtomic {DEFAULT_PEAK_NITS};

        // Kept alive for PyroWave, which reads the create infos after device creation.
        VkApplicationInfo appInfo = {};
        std::vector<const char *> instanceExtensions;
        VkInstanceCreateInfo instanceInfo = {};
        float queuePriority = 1.0f;
        VkDeviceQueueCreateInfo queueInfo = {};
        VkPhysicalDeviceVulkan13Features features13 = {};
        VkPhysicalDeviceVulkan11Features features11 = {};
        VkPhysicalDeviceVulkan12Features features12 = {};
        VkPhysicalDeviceFeatures2 features2 = {};
        VkDeviceCreateInfo deviceInfo = {};

        VkInstance instance = VK_NULL_HANDLE;
        VkSurfaceKHR surface = VK_NULL_HANDLE;
        VkPhysicalDevice physicalDevice = VK_NULL_HANDLE;
        uint32_t queueFamily = 0;
        VkDevice device = VK_NULL_HANDLE;
        VkQueue queue = VK_NULL_HANDLE;

        pyrowave_device pyroDevice = nullptr;
        pyrowave_decoder decoder = nullptr;
        Plane planes[3];
        bool planesInitialized = false;
        bool renderFailed = false;
        bool swapchainStale = false;
        bool framePresented = false;
        bool fragmentPath = false;
        uint64_t lastSizeCheckUs = 0;

        VkFormat swapchainFormat = VK_FORMAT_UNDEFINED;
        VkColorSpaceKHR swapchainColorSpace = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;
        VkPresentModeKHR presentMode = VK_PRESENT_MODE_FIFO_KHR;
        VkSwapchainKHR swapchain = VK_NULL_HANDLE;
        VkExtent2D swapchainExtent = {};
        std::vector<VkImage> swapchainImages;
        std::vector<VkImageView> swapchainViews;
        std::vector<VkFramebuffer> framebuffers;
        std::vector<VkSemaphore> renderDone;

        VkRenderPass renderPass = VK_NULL_HANDLE;
        VkSampler sampler = VK_NULL_HANDLE;
        VkDescriptorSetLayout setLayout = VK_NULL_HANDLE;
        VkPipelineLayout pipelineLayout = VK_NULL_HANDLE;
        VkDescriptorPool descriptorPool = VK_NULL_HANDLE;
        VkDescriptorSet descriptorSet = VK_NULL_HANDLE;
        VkPipeline pipeline = VK_NULL_HANDLE;

        VkCommandPool commandPool = VK_NULL_HANDLE;
        VkCommandBuffer commandBuffer = VK_NULL_HANDLE;
        VkFence frameFence = VK_NULL_HANDLE;
        VkFence decodeFence = VK_NULL_HANDLE;
        VkSemaphore acquireSemaphore = VK_NULL_HANDLE;

        // Timing. Queries 0/1 bracket the decode, 1/2 the colour conversion draw.
        static constexpr uint32_t QUERY_COUNT = 3;
        static constexpr uint64_t STATS_INTERVAL_US = 5'000'000;
        VkCommandBuffer decodeCommandBuffer = VK_NULL_HANDLE;
        VkQueryPool queryPool = VK_NULL_HANDLE;
        bool timestampsSupported = false;
        uint64_t timestampMask = UINT64_MAX;
        int frameRateHz = 60;

        bool queriesPending = false;
        float timestampPeriodNs = 1.0f;

    public:
        // GPU decode time of the most recently completed frame, or 0 when unknown.
        std::atomic<uint32_t> lastGpuDecodeUs {0};  // written by the decode thread, read by any

    private:
        struct {
            uint64_t startUs = 0;
            uint32_t frames = 0;
            uint64_t gpuDecodeUs = 0;
            uint64_t gpuDrawUs = 0;
            uint32_t gpuSamples = 0;
            uint64_t fenceWaitUs = 0;
            uint64_t acquireWaitUs = 0;
            uint64_t presentUs = 0;
        } stats;

        void readTimestamps() {
            if (!queriesPending) {
                return;
            }
            queriesPending = false;
            uint64_t ticks[QUERY_COUNT] = {};
            if (vk.GetQueryPoolResults(device, queryPool, 0, QUERY_COUNT, sizeof(ticks), ticks, sizeof(uint64_t),
                                       VK_QUERY_RESULT_64_BIT) != VK_SUCCESS) {
                return;
            }
            const auto toUs = [this](uint64_t delta) { return uint64_t(double(delta) * timestampPeriodNs / 1000.0); };
            // Even VK_QUERY_RESULT_64_BIT returns only timestampValidBits
            // meaningful bits. Subtract modulo that counter's width so a wrap
            // does not turn a short decode/draw into an enormous duration.
            const uint32_t decodeUs = uint32_t(toUs((ticks[1] - ticks[0]) & timestampMask));
            lastGpuDecodeUs.store(decodeUs, std::memory_order_relaxed);
            stats.gpuDecodeUs += decodeUs;
            stats.gpuDrawUs += toUs((ticks[2] - ticks[1]) & timestampMask);
            stats.gpuSamples++;
        }

        void logStatsIfDue(uint64_t now) {
            if (stats.startUs == 0) {
                stats.startUs = now;
                return;
            }
            if (now - stats.startUs < STATS_INTERVAL_US || stats.frames == 0) {
                return;
            }
            const double seconds = double(now - stats.startUs) / 1e6;
            const double gpuFrames = stats.gpuSamples ? double(stats.gpuSamples) : 1.0;
            LOGI("%.1f fps: GPU decode %.2f ms, GPU draw %.2f ms, wait previous frame %.2f ms, "
                 "wait swapchain image %.2f ms, submit+present %.2f ms (%s)",
                 stats.frames / seconds, stats.gpuDecodeUs / gpuFrames / 1000.0, stats.gpuDrawUs / gpuFrames / 1000.0,
                 stats.fenceWaitUs / double(stats.frames) / 1000.0, stats.acquireWaitUs / double(stats.frames) / 1000.0,
                 stats.presentUs / double(stats.frames) / 1000.0, presentModeName(presentMode));
            stats = {};
            stats.startUs = now;

            // PyroWave's own per-pass GPU timings, to see which stage dominates decode.
            pyrowave_device_report_performance_stats(pyroDevice, [](void *, const char *msg) {
                LOGI("PyroWave pass: %s", msg);
            }, nullptr, true);
        }
    };

    bool probeAvailable() {
        if (!apiVersionSupported()) {
            return false;
        }
        VulkanLoader vk;
        if (!vk.loadGlobal()) {
            return false;
        }
        uint32_t loaderVersion = 0;
        vk.EnumerateInstanceVersion(&loaderVersion);
        if (loaderVersion < VK_API_VERSION_1_3) {
            LOGI("Vulkan loader is older than 1.3; PyroWave unavailable");
            return false;
        }

        VkApplicationInfo appInfo = {VK_STRUCTURE_TYPE_APPLICATION_INFO};
        appInfo.apiVersion = VK_API_VERSION_1_3;
        VkInstanceCreateInfo instanceInfo = {VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
        instanceInfo.pApplicationInfo = &appInfo;
        VkInstance instance = VK_NULL_HANDLE;
        if (vk.CreateInstance(&instanceInfo, nullptr, &instance) != VK_SUCCESS) {
            return false;
        }
        // Only the functions the probe needs; surface functions may be absent here.
        vk.EnumeratePhysicalDevices = reinterpret_cast<PFN_vkEnumeratePhysicalDevices>(
            vk.GetInstanceProcAddr(instance, "vkEnumeratePhysicalDevices"));
        vk.GetPhysicalDeviceProperties = reinterpret_cast<PFN_vkGetPhysicalDeviceProperties>(
            vk.GetInstanceProcAddr(instance, "vkGetPhysicalDeviceProperties"));
        vk.GetPhysicalDeviceFeatures2 = reinterpret_cast<PFN_vkGetPhysicalDeviceFeatures2>(
            vk.GetInstanceProcAddr(instance, "vkGetPhysicalDeviceFeatures2"));
        vk.DestroyInstance = reinterpret_cast<PFN_vkDestroyInstance>(
            vk.GetInstanceProcAddr(instance, "vkDestroyInstance"));

        bool capable = false;
        uint32_t count = 0;
        vk.EnumeratePhysicalDevices(instance, &count, nullptr);
        std::vector<VkPhysicalDevice> devices(count);
        vk.EnumeratePhysicalDevices(instance, &count, devices.data());
        for (auto device : devices) {
            auto probe = probeFeatures(vk, device);
            LOGI("%s (Vulkan %u.%u) PyroWave-capable: %d", probe.name, VK_API_VERSION_MAJOR(probe.apiVersion),
                 VK_API_VERSION_MINOR(probe.apiVersion), probe.ok);
            capable = capable || probe.ok;
        }
        vk.DestroyInstance(instance, nullptr);
        return capable;
    }
}  // namespace

extern "C" {

JNIEXPORT jboolean JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeIsAvailable(JNIEnv *, jclass) {
    // The capability is a property of the driver, so probe once per process.
    static std::once_flag once;
    static bool available = false;
    std::call_once(once, [] { available = probeAvailable(); });
    return available ? JNI_TRUE : JNI_FALSE;
}

JNIEXPORT jlong JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeCreate(JNIEnv *env, jclass, jobject surface,
                                                                      jint width, jint height, jint frameRate,
                                                                      jboolean chroma444, jboolean tenBit) {
    if (surface == nullptr || width <= 0 || height <= 0 || (!chroma444 && ((width & 1) || (height & 1)))) {
        LOGE("PyroWave needs a surface and positive dimensions, even for 4:2:0 (%dx%d)", width, height);
        return 0;
    }
    ANativeWindow *window = ANativeWindow_fromSurface(env, surface);
    if (window == nullptr) {
        return 0;
    }
    auto renderer = std::make_unique<Renderer>();
    if (!renderer->create(window, width, height, frameRate, chroma444, tenBit)) {
        return 0;  // The renderer releases the window.
    }
    LOGI("PyroWave renderer ready for %dx%d %s %d-bit", width, height, chroma444 ? "4:4:4" : "4:2:0", tenBit ? 10 : 8);
    return reinterpret_cast<jlong>(renderer.release());
}

JNIEXPORT void JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeSetHdrMode(JNIEnv *, jclass, jlong handle,
                                                                          jboolean enabled, jfloat peakNits) {
    auto *renderer = reinterpret_cast<Renderer *>(handle);
    if (renderer != nullptr) {
        renderer->setHdrMode(enabled, peakNits);
    }
}

JNIEXPORT jint JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeSubmitFrame(JNIEnv *env, jclass, jlong handle,
                                                                           jbyteArray data, jint length) {
    auto *renderer = reinterpret_cast<Renderer *>(handle);
    if (renderer == nullptr || data == nullptr || length <= 0) {
        return SUBMIT_ERROR;
    }
    // Copy out of the Java array so decode and present do not run inside a JNI
    // critical section. Frames arrive on one thread, so the buffer is reused.
    static thread_local std::vector<uint8_t> frame;
    if (length > env->GetArrayLength(data)) {
        return SUBMIT_ERROR;
    }
    frame.resize(size_t(length));
    env->GetByteArrayRegion(data, 0, length, reinterpret_cast<jbyte *>(frame.data()));
    return renderer->submit(frame.data(), frame.size());
}

// Per-packet delivery: packets holds two ints per packet, the payload length and
// flags (bit 0 lost, bit 1 starts a record), tiling the frame in order.
JNIEXPORT jint JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeSubmitPacketFrame(JNIEnv *env, jclass, jlong handle,
                                                                                 jbyteArray data, jint length,
                                                                                 jintArray packets, jint packetCount,
                                                                                 jint criticalPackets) {
    auto *renderer = reinterpret_cast<Renderer *>(handle);
    if (renderer == nullptr || data == nullptr || length <= 0 || packets == nullptr || packetCount <= 0 ||
        criticalPackets < 0) {
        return SUBMIT_ERROR;
    }
    if (length > env->GetArrayLength(data) || jlong(packetCount) * 2 > env->GetArrayLength(packets)) {
        return SUBMIT_ERROR;
    }
    static thread_local std::vector<uint8_t> frame;
    static thread_local std::vector<jint> map;
    static thread_local std::vector<PacketSegment> segments;
    frame.resize(size_t(length));
    env->GetByteArrayRegion(data, 0, length, reinterpret_cast<jbyte *>(frame.data()));
    map.resize(size_t(packetCount) * 2);
    env->GetIntArrayRegion(packets, 0, packetCount * 2, map.data());
    segments.clear();
    size_t offset = 0;
    for (jint i = 0; i < packetCount; ++i) {
        const jint packetLength = map[size_t(i) * 2];
        const jint flags = map[size_t(i) * 2 + 1];
        if (packetLength <= 0 || size_t(packetLength) > frame.size() - offset) {
            return SUBMIT_ERROR;
        }
        segments.push_back({offset, size_t(packetLength), (flags & 0x1) != 0, (flags & 0x2) != 0});
        offset += size_t(packetLength);
    }
    if (offset != frame.size()) {
        return SUBMIT_ERROR;
    }
    return renderer->submit(frame.data(), frame.size(), segments, size_t(criticalPackets));
}

JNIEXPORT jint JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeGetLastGpuDecodeUs(JNIEnv *, jclass, jlong handle) {
    auto *renderer = reinterpret_cast<Renderer *>(handle);
    return renderer != nullptr ? jint(renderer->lastGpuDecodeUs.load(std::memory_order_relaxed)) : 0;
}

JNIEXPORT void JNICALL
Java_com_limelight_binding_video_PyroWaveDecoderRenderer_nativeDestroy(JNIEnv *, jclass, jlong handle) {
    delete reinterpret_cast<Renderer *>(handle);
}

}  // extern "C"
