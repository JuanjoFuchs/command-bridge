package dev.commandbridge.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** A `played` receipt says what the app saw of the output, and a clip it knows was inaudible comes back cut. */
class AudibleTest {
    private val heard = Audible.Facts(routed = AudioRoute.TYPE_BUILTIN_SPEAKER, volume = 5, volumeMin = 1, volumeMax = 10,
        streamMuted = false, mode = 3, commDevice = AudioRoute.TYPE_BUILTIN_SPEAKER, wanted = AudioRoute.TYPE_BUILTIN_SPEAKER,
        underruns = 0, screenOn = true)

    @Test fun aClipOnTheLoudspeakerAtSomeVolumeIsNotCalledInaudible() {
        assertNull(Audible.inaudible(heard))
    }

    @Test fun aMutedStreamOrAZeroVolumeIsInaudible() {
        assertEquals("muted", Audible.inaudible(heard.copy(streamMuted = true)))
        assertEquals("volume_0", Audible.inaudible(heard.copy(volume = 0, volumeMin = 0)))
    }

    @Test fun theEarpieceIsInaudibleUnlessHePickedIt() {
        val ear = heard.copy(routed = AudioRoute.TYPE_BUILTIN_EARPIECE)
        assertEquals("earpiece", Audible.inaudible(ear))
        assertEquals("earpiece", Audible.inaudible(ear.copy(wanted = null)))
        assertNull(Audible.inaudible(ear.copy(wanted = AudioRoute.TYPE_BUILTIN_EARPIECE)))
    }

    @Test fun noRoutedDeviceIsNotCertainSoItOnlyRidesInTheFacts() {
        val none = heard.copy(routed = null)
        assertNull(Audible.inaudible(none))
        assertTrue(Audible.json(none).isNull("routed"))
    }

    @Test fun theOutBlockCarriesEveryField() {
        val o = Audible.json(heard)
        for (k in listOf("routed", "volume", "volume_min", "volume_max", "stream_muted", "mode", "comm_device",
                "wanted", "underruns", "screen_on")) assertTrue(k, o.has(k))
        assertEquals(5, o.getInt("volume"))
    }
}
