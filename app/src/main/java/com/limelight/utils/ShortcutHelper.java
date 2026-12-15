package com.limelight.utils;

import android.annotation.TargetApi;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.ShortcutInfo;
import android.content.pm.ShortcutManager;
import android.graphics.Bitmap;
import android.graphics.drawable.Icon;
import android.net.Uri;
import android.os.Build;
import android.widget.Toast;

import com.limelight.R;
import com.limelight.LimeLog;
import com.limelight.nvstream.http.ComputerDetails;
import com.limelight.nvstream.http.NvApp;

import java.io.IOException;
import java.io.OutputStream;
import java.util.Collections;
import java.util.LinkedList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class ShortcutHelper {

    private static final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final ShortcutManager sm;
    private final Activity context;
    private final TvChannelHelper tvChannelHelper;

    public static final int REQUEST_CODE_EXPORT_ART_FILE = 778; // Unique request code
    public static String artFileContentToExport;

    public static final String KEY_HOST_UUID = "host_uuid";
    public static final String KEY_HOST_NAME = "host_name";
    public static final String KEY_APP_UUID = "app_uuid";
    public static final String KEY_APP_NAME = "app_name";
    public static final String KEY_APP_ID = "app_id";

    public ShortcutHelper(Activity context) {
        this.context = context;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
            sm = context.getSystemService(ShortcutManager.class);
        }
        else {
            sm = null;
        }
        this.tvChannelHelper = new TvChannelHelper(context);
    }

    @TargetApi(Build.VERSION_CODES.N_MR1)
    private void reapShortcutsForDynamicAdd() {
        List<ShortcutInfo> dynamicShortcuts = sm.getDynamicShortcuts();
        while (!dynamicShortcuts.isEmpty() && dynamicShortcuts.size() >= sm.getMaxShortcutCountPerActivity()) {
            ShortcutInfo maxRankShortcut = dynamicShortcuts.get(0);
            for (ShortcutInfo scut : dynamicShortcuts) {
                if (maxRankShortcut.getRank() < scut.getRank()) {
                    maxRankShortcut = scut;
                }
            }
            sm.removeDynamicShortcuts(Collections.singletonList(maxRankShortcut.getId()));
        }
    }

    @TargetApi(Build.VERSION_CODES.N_MR1)
    private List<ShortcutInfo> getAllShortcuts() {
        LinkedList<ShortcutInfo> list = new LinkedList<>();
        list.addAll(sm.getDynamicShortcuts());
        list.addAll(sm.getPinnedShortcuts());
        return list;
    }

    @TargetApi(Build.VERSION_CODES.N_MR1)
    private ShortcutInfo getInfoForId(String id) {
        List<ShortcutInfo> shortcuts = getAllShortcuts();

        for (ShortcutInfo info : shortcuts) {
            if (info.getId().equals(id)) {
                return info;
            }
        }

        return null;
    }

    @TargetApi(Build.VERSION_CODES.N_MR1)
    private boolean isExistingDynamicShortcut(String id) {
        for (ShortcutInfo si : sm.getDynamicShortcuts()) {
            if (si.getId().equals(id)) {
                return true;
            }
        }

        return false;
    }

    public void reportComputerShortcutUsed(final ComputerDetails computer) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
            executor.execute(new Runnable() {
                @Override
                public void run() {
                    if (getInfoForId(computer.uuid) != null) {
                        sm.reportShortcutUsed(computer.uuid);
                    }
                }
            });
        }
    }

    public void reportGameLaunched(final ComputerDetails computer, final NvApp app) {
        executor.execute(new Runnable() {
            @Override
            public void run() {
                tvChannelHelper.createTvChannel(computer);
                tvChannelHelper.addGameToChannel(computer, app);
            }
        });
    }

    public void createAppViewShortcut(final ComputerDetails computer, final boolean forceAdd, final boolean newlyPaired) {
        executor.execute(new Runnable() {
            @Override
            public void run() {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
                    ShortcutInfo sinfo = new ShortcutInfo.Builder(context, computer.uuid)
                            .setIntent(ServerHelper.createPcShortcutIntent(context, computer))
                            .setShortLabel(computer.name)
                            .setLongLabel(computer.name)
                            .setIcon(Icon.createWithResource(context, R.mipmap.ic_pc_scut))
                            .build();

                    ShortcutInfo existingSinfo = getInfoForId(computer.uuid);
                    if (existingSinfo != null) {
                        // Update in place
                        sm.updateShortcuts(Collections.singletonList(sinfo));
                        sm.enableShortcuts(Collections.singletonList(computer.uuid));
                    }

                    // Reap shortcuts to make space for this if it's new
                    // NOTE: This CAN'T be an else on the above if, because it's
                    // possible that we have an existing shortcut but it's not a dynamic one.
                    if (!isExistingDynamicShortcut(computer.uuid)) {
                        // To avoid a random carousel of shortcuts popping in and out based on polling status,
                        // we only add shortcuts if it's not at the limit or the user made a conscious action
                        // to interact with this PC.

                        if (forceAdd) {
                            // This should free an entry for us to add one below
                            reapShortcutsForDynamicAdd();
                        }

                        // We still need to check the maximum shortcut count even after reaping,
                        // because there's a possibility that it could be zero.
                        if (sm.getDynamicShortcuts().size() < sm.getMaxShortcutCountPerActivity()) {
                            // Add a shortcut if there is room
                            sm.addDynamicShortcuts(Collections.singletonList(sinfo));
                        }
                    }
                }

                if (newlyPaired) {
                    // Avoid hammering the channel API for each computer poll because it will throttle us
                    tvChannelHelper.createTvChannel(computer);
                    tvChannelHelper.requestChannelOnHomeScreen(computer);
                }
            }
        });
    }

    public void createAppViewShortcutForOnlineHost(ComputerDetails details) {
        createAppViewShortcut(details, false, false);
    }

    private String getShortcutIdForGame(ComputerDetails computer, NvApp app) {
        return computer.uuid + app.getAppId();
    }

    @TargetApi(Build.VERSION_CODES.O)
    public void createPinnedGameShortcut(final ComputerDetails computer, final NvApp app, final Bitmap iconBits, final Runnable onFailure) {
        executor.execute(new Runnable() {
            @Override
            public void run() {
                boolean pinned = false;
                if (sm.isRequestPinShortcutSupported()) {
                    Icon appIcon;

                    if (iconBits != null) {
                        appIcon = Icon.createWithAdaptiveBitmap(iconBits);
                    } else {
                        appIcon = Icon.createWithResource(context, R.mipmap.ic_pc_scut);
                    }

                    ShortcutInfo sInfo = new ShortcutInfo.Builder(context, getShortcutIdForGame(computer, app))
                        .setIntent(ServerHelper.createAppShortcutIntent(context, computer, app))
                        .setShortLabel(app.getAppName() + " (" + computer.name + ")")
                        .setIcon(appIcon)
                        .build();

                    pinned = sm.requestPinShortcut(sInfo, null);
                }

                if (!pinned && onFailure != null) {
                    context.runOnUiThread(onFailure);
                }
            }
        });
    }

    public void disableComputerShortcut(final ComputerDetails computer, final CharSequence reason) {
        executor.execute(new Runnable() {
            @Override
            public void run() {
                tvChannelHelper.deleteChannel(computer);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
                    // Delete the computer shortcut itself
                    if (getInfoForId(computer.uuid) != null) {
                        sm.disableShortcuts(Collections.singletonList(computer.uuid), reason);
                    }

                    // Delete all associated app shortcuts too
                    List<ShortcutInfo> shortcuts = getAllShortcuts();
                    LinkedList<String> appShortcutIds = new LinkedList<>();
                    for (ShortcutInfo info : shortcuts) {
                        if (info.getId().startsWith(computer.uuid)) {
                            appShortcutIds.add(info.getId());
                        }
                    }
                    sm.disableShortcuts(appShortcutIds, reason);
                }
            }
        });
    }

    public void disableAppShortcut(final ComputerDetails computer, final NvApp app, final CharSequence reason) {
        executor.execute(new Runnable() {
            @Override
            public void run() {
                tvChannelHelper.deleteProgram(computer, app);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
                    String id = getShortcutIdForGame(computer, app);
                    if (getInfoForId(id) != null) {
                        sm.disableShortcuts(Collections.singletonList(id), reason);
                    }
                }
            }
        });
    }

    public void enableAppShortcut(final ComputerDetails computer, final NvApp app) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
            executor.execute(new Runnable() {
                @Override
                public void run() {
                    String id = getShortcutIdForGame(computer, app);
                    if (getInfoForId(id) != null) {
                        sm.enableShortcuts(Collections.singletonList(id));
                    }
                }
            });
        }
    }

    /**
     * Host-supplied names go into .art lines verbatim; a name carrying a line break
     * would append a line of its own ("[host_uuid] other") and retarget the shortcut
     * when the file is imported. One value, one line.
     */
    static String artValue(String value) {
        return value == null ? "" : value.replace('\r', ' ').replace('\n', ' ').trim();
    }

    public void exportLauncherFile(ComputerDetails computer, NvApp app) {
        if (computer == null || computer.uuid == null || computer.uuid.isEmpty() ||
            computer.name == null || computer.name.isEmpty()) {
            Toast.makeText(context, R.string.export_launcher_computer_details_incomplete, Toast.LENGTH_LONG).show();
            LimeLog.warning("exportLauncherFile: Computer details incomplete.");
            return;
        }

        if (app == null || app.getAppName() == null || app.getAppName().isEmpty() || app.getAppUUID() == null || app.getAppUUID().isEmpty()) {
            Toast.makeText(context, R.string.export_launcher_app_details_incomplete, Toast.LENGTH_LONG).show();
            LimeLog.warning("exportLauncherFile: App details incomplete.");
            return;
        }

        StringBuilder sb = new StringBuilder();
        sb.append("# Artemis app entry\n");
        sb.append("# Generated by Artemis for Android\n\n");

        sb.append("[").append(KEY_HOST_UUID).append("] ").append(artValue(computer.uuid)).append("\n");
        sb.append("[").append(KEY_HOST_NAME).append("] ").append(artValue(computer.name)).append("\n");

        if (app.getAppUUID() != null && !app.getAppUUID().isEmpty()) {
            sb.append("[").append(KEY_APP_UUID).append("] ").append(artValue(app.getAppUUID())).append("\n");
        }
        if (app.getAppName() != null && !app.getAppName().isEmpty()) {
            sb.append("[").append(KEY_APP_NAME).append("] ").append(artValue(app.getAppName())).append("\n");
        } else {
            if (app.getAppId() > 0) {
                sb.append("[").append(KEY_APP_ID).append("] ").append(app.getAppId()).append("\n");
            }
        }

        artFileContentToExport = sb.toString();

        String fileName = app.getAppName().trim() + ".art";

        Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        // Using "application/octet-stream" for generic binary data
        // Since .art is a custom format, octet-stream is safer, or a custom MIME type could be defined.
        intent.setType("application/octet-stream");
        intent.putExtra(Intent.EXTRA_TITLE, fileName);

        try {
            context.startActivityForResult(intent, REQUEST_CODE_EXPORT_ART_FILE);
        } catch (Exception e) {
            LimeLog.severe("Failed to start activity for file export: " + e.getMessage());
            Toast.makeText(context, context.getString(R.string.failed_to_initiate_file_export, e.getMessage()), Toast.LENGTH_LONG).show();
            artFileContentToExport = null; // Clear content if we can't even start the activity
        }
    }

    public static void writeArtFileToUri(Activity activityContext, Uri uri) {
        if (uri == null) {
            LimeLog.warning("writeArtFileToUri: URI is null.");
            Toast.makeText(activityContext, R.string.file_export_failed_no_location_selected, Toast.LENGTH_LONG).show();
            artFileContentToExport = null; // Clear if URI is null
            return;
        }

        if (artFileContentToExport == null || artFileContentToExport.isEmpty()) {
            LimeLog.warning("writeArtFileToUri: No content to export.");
            // Potentially the content was cleared due to an earlier error or state loss.
            // Or this method was called inappropriately.
            Toast.makeText(activityContext, R.string.file_export_failed_no_content_to_write, Toast.LENGTH_LONG).show();
            return;
        }

        try (OutputStream outputStream = activityContext.getContentResolver().openOutputStream(uri)) {
            if (outputStream != null) {
                outputStream.write(artFileContentToExport.getBytes());
                outputStream.flush(); // Ensure all data is written
                LimeLog.info("Successfully wrote .art file to: " + uri.toString());
                Toast.makeText(activityContext, R.string.file_exported_successfully, Toast.LENGTH_SHORT).show();
            } else {
                LimeLog.severe("Failed to open output stream for URI: " + uri.toString());
                Toast.makeText(activityContext, R.string.failed_to_open_file_for_writing, Toast.LENGTH_LONG).show();
            }
        } catch (IOException e) {
            LimeLog.severe("Error writing .art file to URI: " + uri.toString() + " - " + e.getMessage());
            Toast.makeText(activityContext, activityContext.getString(R.string.error_writing_file, e.getMessage()), Toast.LENGTH_LONG).show();
        } catch (Exception e) {
            LimeLog.severe("Unexpected error writing .art file to URI: " + uri.toString() + " - " + e.getMessage());
            Toast.makeText(activityContext, R.string.unexpected_error_during_file_export, Toast.LENGTH_LONG).show();
        }
        finally {
            artFileContentToExport = null; // Clear content after attempt
        }
    }
}
