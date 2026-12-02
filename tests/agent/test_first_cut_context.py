import unittest

from omni_story.agent.first_cut_context import bridge, memories, memory_snapshot


class FirstCutContextTest(unittest.TestCase):
    def test_two_donor_cases_with_equal_relevance_have_stable_order(self):
        rows = [dict(kind="case", id=k, stage="scene", cues=["交谈"], text=k) for k in ("a", "b")]
        for order in (rows, list(reversed(rows))):
            donor = dict(donor="training", donor_reference_sha256="other", library_sha256="index", records=order)
            snap = memory_snapshot(donor, "target", "index")
            self.assertEqual([x["ref"] for x in memories(snap, "两个人交谈", {})["previous_cases"]],
                             ["training/b", "training/a"])

    def test_reference_cannot_read_its_own_observations(self):
        donor = {
            "donor": "training",
            "donor_reference_sha256": "source-film",
            "library_sha256": "index",
            "records": [],
        }
        with self.assertRaises(ValueError):
            memory_snapshot(donor, "source-film", "index")
        with self.assertRaises(ValueError):
            memory_snapshot(donor, "different-film", "new-index")
        with self.assertRaises(ValueError):
            memory_snapshot(
                dict(donor, records=[{"kind": "skill"}]), "different-film", "index"
            )

    def test_overlapping_source_window_survives_rename(self):
        fact = {
            "id": "closed",
            "kind": "fact",
            "stage": "dialogue",
            "source_sha": "video",
            "start": 10,
            "end": 12,
            "actor": "library actor",
            "text": "mouth closed",
        }
        donor = {
            "donor": "training",
            "donor_reference_sha256": "old-film",
            "library_sha256": "index",
            "records": [fact],
        }
        snap = memory_snapshot(donor, "another-film", "index")
        windows = {
            "renamed": {"source_sha": "video", "start": 11, "end": 14},
            "excluded": {"source_sha": "another", "start": 11, "end": 14},
        }
        hits = memories(snap, "", windows)["observed_source_ranges"]
        self.assertEqual(set(hits), {"renamed"})
        self.assertEqual(
            (hits["renamed"][0]["from_s"], hits["renamed"][0]["to_s"]), (0, 1)
        )
        self.assertEqual(hits["renamed"][0]["ref"], "training/closed")

    def test_numeric_scene_alias_cannot_invent_a_window_or_select_an_ambiguous_id(self):
        from omni_story.agent.first_cut_context import nominate

        class Model:
            def ask(self, stage, instruction, inputs, validate, budget):
                return validate({"ids": [9]})

        self.assertEqual(nominate(Model(), "stage", "", {}, ["s009"], 1), ["s009"])
        for candidates in (["s009:1"], ["s009", "s09"], ["s011"]):
            with self.assertRaises(ValueError):
                nominate(Model(), "stage", "", {}, candidates, 1)

    def test_locked_voice_owns_speaker_and_clock(self):
        class Model:
            def ask(self, stage, instruction, inputs, validate, budget):
                return validate(
                    {
                        "events": [{"id": "e", "purpose": "reply", "actors": ["one"]}],
                        "turns": [
                            {
                                "id": "T1",
                                "event": "e",
                                "listener": "?",
                                "speaker": "other",
                                "duration_frames": 700,
                            }
                        ],
                    }
                )

        task = {
            "cast": {"one": "appearance"},
            "cues": [
                {
                    "id": 1,
                    "role": "one",
                    "text": "yes",
                    "a": 10,
                    "speech": [16000, 32001],
                }
            ],
        }
        turn = bridge(Model(), {}, task)["turns"][0]
        self.assertEqual(
            (turn["speaker"], turn["output_start"], turn["duration_frames"]),
            ("one", 10, 11),
        )


class ProductionModelTest(unittest.TestCase):
    def test_observation_receipt_must_match_brain_and_can_resume(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch

        from omni_story.agent.glm_footage import observe

        client = SimpleNamespace(model="glm-5.3-flash", key="fixture", url="fixture")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / "fixture.mp4"
            clip.write_bytes(b"media fixture")

            def reply(model):
                return {
                    "model": model,
                    "choices": [{"message": {"content": '{"seen":true}'}}],
                }

            with (
                patch(
                    "omni_story.agent.glm_footage.http_post",
                    return_value=reply("other"),
                ),
                self.assertRaisesRegex(ValueError, "模型不一致"),
            ):
                observe(client, root / "bad", clip, "question", lambda x: x)
            with patch(
                "omni_story.agent.glm_footage.http_post",
                return_value=reply(client.model),
            ) as post:
                for _ in range(2):
                    self.assertEqual(
                        observe(client, root / "ok", clip, "question", lambda x: x),
                        {"seen": True},
                    )
                self.assertEqual(post.call_count, 1)
