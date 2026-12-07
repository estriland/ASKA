"""Offline checks with generated tones only. No user files, recognizer or GPU needed."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

import prepare as p


def tone(hz, scale=.1, rate=16000):
    return (scale * np.sin(2*np.pi*hz*np.arange(rate)/rate)).astype("float32")


class RecipeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.src, self.work = self.home/"录音", self.home/"work"
        self.src.mkdir()

    def clip(self, name, hz, text=None, scale=.1):
        wav = self.src/(name+".wav")
        sf.write(wav, tone(hz, scale), 16000)
        if text is not None:
            wav.with_suffix(".txt").write_text(text, encoding="utf-8")
        return wav

    def test_override_and_source_preserved(self):
        f = self.clip("a", 220, "我改过的台词。")
        before = p.sha(f)
        result = dict(text="自动转写", emotion="<|HAPPY|>", event="<|Speech|>", confidence=None)
        with mock.patch.object(p, "make_recognizer", return_value=lambda _: result):
            p.scan(self.src, self.work, "zh")
        raw = p.lines(self.work/"raw.jsonl")[0]
        edits = p.lines(self.work/"review.jsonl")
        self.assertEqual(raw["sensevoice"], result)
        self.assertEqual(edits[0]["text"], "我改过的台词。")
        self.assertEqual(edits[0]["emotion"], "happy")
        edits[0]["instruct"] = "慢一点，句尾收住。"
        override = self.home/"new.jsonl"
        p.write_lines(override, edits)
        out = self.home/"ready"
        p.export(self.work, out, reviewed=override)
        row = p.lines(out/"train.jsonl")[0]
        self.assertEqual(row["instruct"], edits[0]["instruct"])
        self.assertEqual(row["ref_audio"], row["audio"])
        self.assertEqual(sf.info(out/row["audio"]).samplerate, 24000)
        self.assertIsNone(p.lines(self.work/"review.jsonl")[0]["instruct"])
        self.assertEqual(p.sha(f), before)
        with self.assertRaises(FileExistsError):
            p.scan(self.src, self.work, "zh", manual=True)
        with self.assertRaises(FileExistsError):
            p.export(self.work, out)

    def test_group_gain_not_per_clip(self):
        self.clip("a", 180, "甲", .015)
        self.clip("b", 220, "乙", .06)
        self.clip("c", 300, "丙", .96)
        p.scan(self.src, self.work, "zh", manual=True)
        rows = p.lines(self.work/"review.jsonl")
        for r, split in zip(rows, ("train", "train", "valid")):
            r["split"] = split
        edited = self.home/"checked.jsonl"
        p.write_lines(edited, rows)
        out = self.home/"out"
        p.export(self.work, out, target=-18, reviewed=edited)
        a, b = p.lines(out/"train.jsonl")
        c, = p.lines(out/"valid.jsonl")
        self.assertGreater(a["gain_db"], 0)
        self.assertEqual(a["gain_db"], b["gain_db"])
        self.assertLess(c["gain_db"], a["gain_db"])
        self.assertNotEqual(c["ref_audio"], c["audio"])
        self.assertEqual(c["ref_audio"], a["ref_audio"])
        x = sf.read(out/a["audio"])[0]
        y = sf.read(out/b["audio"])[0]
        self.assertAlmostEqual(np.std(y)/np.std(x), 4, places=2)
        self.assertLessEqual(np.max(np.abs(sf.read(out/c["audio"])[0])), .892)

    def test_connected_groups_and_same_text(self):
        rows = [dict(id="a", group="one", source="1", text="こんばんは！", split="train"),
                dict(id="b", group="two", source="2", text="こんばんは", split="auto"),
                dict(id="c", group="two", source="3", text="おはよう", split="valid")]
        with self.assertRaises(ValueError):
            p.partition(rows)
        rows[2]["split"] = "auto"
        p.partition(rows)
        self.assertEqual({r["split"] for r in rows}, {"train"})

    def test_duplicate_and_wrong_review_refused(self):
        self.clip("a", 260, "甲")
        self.clip("b", 260, "乙")
        p.scan(self.src, self.work, "zh", manual=True)
        with self.assertRaisesRegex(ValueError, "重复"):
            p.export(self.work, self.home/"bad")
        edits = p.lines(self.work/"review.jsonl")
        edits[0]["pcm_sha256"] = "wrong"
        edited = self.home/"other.jsonl"
        p.write_lines(edited, edits)
        with self.assertRaisesRegex(ValueError, "不匹配"):
            p.export(self.work, self.home/"bad", reviewed=edited)

    def test_reuse_review_across_rescans_but_reject_changed_work_file(self):
        self.clip("one", 260, "我在这里。")
        p.scan(self.src, self.work, "zh", manual=True)
        second = self.home/"second"
        p.scan(self.src, second, "zh", manual=True)
        check = self.work/"review.jsonl"
        row = p.lines(check)[0]
        self.assertIn("pcm_sha256", row)
        self.assertNotIn("audio_sha256", row)
        p.export(second, self.home/"ready", reviewed=check)
        (second/"clips"/"u000001.wav").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "已变化"):
            p.export(second, self.home/"bad", reviewed=check)

    def test_unknown_is_not_neutral(self):
        self.assertEqual(p.emotion("<|EMO_UNKNOWN|>"), "unknown")
        self.assertEqual(p.emotion("<|ANGRY|>"), "angry")
        self.assertEqual(p.emotion("开心"), "happy")
        row = dict(language="Japanese", instruct=None, emotion="unknown", rate=5,
                   measures={"end_st":None, "pitch_hz":None})
        self.assertEqual(p.derive(row, {"rates":{}}), "")
        row["emotion"] = "sad"
        self.assertIn("悲し", p.derive(row, {"rates":{}}))
        row["instruct"] = ""
        self.assertEqual(p.derive(row, {"rates":{}}), "")

    def test_split_only_at_long_pause(self):
        part = tone(210, rate=p.SR)
        samples = np.concatenate([part, np.zeros(p.SR), part])
        segments = list(p.split_pauses(samples))
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0][1], segments[1][0])
        self.assertEqual(sum(b-a for a,b in segments), len(samples))

    def test_no_speech_and_html_escaping(self):
        self.clip("blank", 0, "空音频")
        self.clip("plain", 320, "</script><script>alert(1)</script>")
        self.clip("without", 210)
        p.scan(self.src, self.work, "zh", manual=True)
        self.assertEqual(len(p.lines(self.work/"rejected.jsonl")), 1)
        self.assertFalse(p.lines(self.work/"review.jsonl")[1]["include"])
        self.assertNotIn("</script><script>alert", (self.work/"review.html").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
