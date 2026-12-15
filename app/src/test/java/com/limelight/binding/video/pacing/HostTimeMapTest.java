/*
 * Adapted from Clue, ClueClient/app/src/test/java/com/clue/video/HostTimeMapTest.java,
 * https://github.com/DanielD2G/Clue
 * Copyright (C) the Clue contributors. Licensed under GPL-3.0.
 * Modified for this fork: moved to this package; one test added for an
 * unknown host time.
 */
package com.limelight.binding.video.pacing;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public class HostTimeMapTest {
    @Test
    public void rememberedPtsGivesHostTimeInNanoseconds() {
        HostTimeMap map = new HostTimeMap();
        map.put(16_666, 1_000_000);
        assertEquals(1_000_000_000L, map.hostTimeNs(16_666));
    }

    @Test
    public void unknownPtsGivesMinusOne() {
        HostTimeMap map = new HostTimeMap();
        map.put(16_666, 1_000_000);
        assertEquals(-1, map.hostTimeNs(33_333));
    }

    @Test
    public void keepsTheNewest32Frames() {
        HostTimeMap map = new HostTimeMap();
        for (int i = 1; i <= HostTimeMap.SLOTS + 1; i++) {
            map.put(i * 100L, i * 10L);
        }
        // Frame 1 was overwritten by frame 33; frames 2 to 33 remain.
        assertEquals(-1, map.hostTimeNs(100));
        assertEquals(20_000L, map.hostTimeNs(200));
        assertEquals(330_000L, map.hostTimeNs(3_300));
    }

    @Test
    public void newestEntryWinsForARepeatedPts() {
        HostTimeMap map = new HostTimeMap();
        map.put(500, 1);
        map.put(600, 2);
        map.put(500, 3);
        assertEquals(3_000L, map.hostTimeNs(500));
    }

    @Test
    public void unknownHostTimeStaysNegative() {
        HostTimeMap map = new HostTimeMap();
        map.put(700, -1);
        assertTrue(map.hostTimeNs(700) < 0);
    }
}
