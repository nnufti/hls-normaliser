import unittest

from app.tsmux import APID, PMTPID, TS, VPID, Demux, Muxer


class DemuxRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.mux = Muxer()
        self.types = {"v": (0x1B, b""), "a": (0x0F, b"")}
        self.pes = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05\x21\x00\x01\x00\x01" + bytes(10)
        self.valid = self.mux._pat_pmt(self.types) + self.mux._packetize(VPID, self.pes)

    def assert_recovers(self, damaged):
        demux = Demux()
        pes = demux.feed(damaged + self.valid)
        self.assertEqual(demux.types(), self.types)
        self.assertEqual([(p.kind, bytes(p.data)) for p in pes], [("v", self.pes)])

    def test_invalid_adaptation_length_does_not_end_playback(self):
        for length in (183, 184, 255):
            for pid in (0, PMTPID, VPID):
                with self.subTest(length=length, pid=pid):
                    packet = bytes([0x47, 0x40 | (pid >> 8), pid & 255, 0x30, length])
                    self.assert_recovers(packet + bytes(TS - len(packet)))

    def test_short_psi_sections_do_not_end_playback(self):
        for pid, table in ((0, 0), (PMTPID, 2)):
            with self.subTest(pid=pid):
                damaged = self.mux._pat_pmt(self.types)
                damaged += self.mux._psi_packet(pid, bytes([table, 0xB0, 0]))
                self.assert_recovers(damaged)

    def test_transport_error_packet_is_not_forwarded(self):
        damaged = bytearray(self.mux._packetize(APID, b"\x00\x00\x01\xc0" + bytes(20)))
        damaged[1] |= 0x80
        self.assert_recovers(self.mux._pat_pmt(self.types) + damaged)

    def test_truncated_pes_headers_do_not_interrupt_remuxing(self):
        pts_dts = b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + bytes(10)
        for header in (self.pes[:3], self.pes[:13], pts_dts[:14], pts_dts[:18]):
            with self.subTest(length=len(header)):
                demux = Demux()
                damaged = self.mux._pat_pmt(self.types) + self.mux._packetize(VPID, header)
                pes = demux.feed(damaged + self.valid)
                output = self.mux.segment(pes, demux.types())
                self.assertEqual(len(Demux().feed(output)), 1)

    def test_invalid_pointer_discards_partial_section(self):
        demux = Demux()
        demux.psi[0] = bytearray(b"partial")
        self.assertIsNone(demux._section(0, b"\xff", True))
        self.assertNotIn(0, demux.psi)

    def test_valid_adaptation_only_packet_is_allowed(self):
        packet = bytes([0x47, VPID >> 8, VPID & 255, 0x20, 183]) + bytes(183)
        video = self.pes + bytes(200)
        chunks = self.mux._packetize(VPID, video)
        stream = self.mux._pat_pmt(self.types) + chunks[:TS] + packet + chunks[TS:]
        self.assertEqual([p.data for p in Demux().feed(stream)], [video])


if __name__ == "__main__":
    unittest.main()
