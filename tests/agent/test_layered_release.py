"""Exercise the installed release path with real media and deterministic model responses."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from omni_story.app.infrastructure import luna
from omni_story.app.infrastructure.media import audio_hash, ff, inspect, read, save, sha
from omni_story.app.presentation.cli import main


def test_reference_through_freeze_and_offline_resume(tmp_path, monkeypatch):
    clip, audio = tmp_path / "scene.mp4", tmp_path / "track.m4a"
    ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=30",
        "-t",
        "2",
        "-c:v",
        "libx264",
        clip,
    )
    ff("-f", "lavfi", "-i", "sine=frequency=500:duration=2", "-c:a", "aac", audio)
    line = {"role": "甲", "out": [0, 60], "text": "你好"}
    clock = tmp_path / "clock.json"
    save(
        clock,
        {
            "fps": 30,
            "total_frames": 60,
            "audio_sha256": audio_hash(audio),
            "lines": [line],
        },
    )
    catalog = tmp_path / "catalog.json"
    save(
        catalog,
        {
            "scenes": {"s1": ["空地", "场|内容甲站在空地讲话。"]},
            "windows": {
                "s1:1": {
                    "source": str(clip),
                    "source_sha": sha(clip),
                    "start": 0.0,
                    "end": 2.0,
                    "action": "甲讲话",
                    "speech": "你好",
                    "people": ["甲"],
                }
            },
        },
    )
    reference = {
        "scenes": [
            {
                "id": "S1",
                "roles": ["甲"],
                "queries": ["讲话"],
                "place": "空地",
                "mode": "monologue",
                "turns": [],
            }
        ],
        "role_key": {"甲": "发言者"},
        "gag": {k: "讲话" for k in ("setup", "turn", "payoff", "carried_by_dubbing")},
    }
    shortlist = {"scenes": [{"id": "S1", "ranked": ["s1"]}]}
    selection = {
        "scenes": [
            {
                "id": "S1",
                "first": "s1:1",
                "last": "s1:1",
                "cast": {"甲": "小动物"},
                "gap": "",
            }
        ],
        "gag_bridge": "靠原声",
    }
    edit = {
        "bindings": [
            {
                "role": "R1",
                "appearance": "小动物",
                "shots": [{"source": "S1", "start": 0, "end": 60}],
            }
        ]
    }
    messages = [
        {"role": "assistant", "content": json.dumps(obj)}
        for obj in (reference, shortlist, selection)
    ]
    for i, (name, args) in enumerate(
        [
            ("edit_dialogue", edit),
            (
                "finish",
                {"verdict": "with_limitations", "issues": [], "reason": "片段有限"},
            ),
        ]
    ):
        messages.append(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"call{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            }
        )
    requests = []

    def dispatch(wire, timeout):
        payload = json.loads(wire.data)
        assert payload["model"] == "gpt-6-luna"
        message = messages[len(requests)]
        requests.append(payload)
        response = io.BytesIO(
            json.dumps(
                {
                    "model": payload["model"],
                    "usage": {"total_tokens": 11},
                    "choices": [
                        {
                            "finish_reason": "tool_calls"
                            if "tool_calls" in message
                            else "stop",
                            "message": message,
                        }
                    ],
                }
            ).encode()
        )
        response.headers = {"x-request-id": str(len(requests))}
        return response

    monkeypatch.delenv("MONTAGE_SSH", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-offline-credential")
    monkeypatch.setenv("MONTAGE_PROVIDER_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setattr(
        luna.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=dispatch)
    )
    root = tmp_path / "run"
    argv = [
        "produce",
        "--reference-video",
        str(clip),
        "--clock",
        str(clock),
        "--catalog",
        str(catalog),
        "--audio",
        str(audio),
        "--run",
        str(root),
        "--provider",
        "luna",
    ]
    assert main(argv) == 0
    receipt = read(root / "freeze.json")
    film = Path(receipt["film"])
    assert film.is_file() and sha(film) == receipt["film_sha"]
    assert (
        int(next(v for v in inspect(film) if v["codec_type"] == "video")["nb_frames"])
        == 60
    )
    assert audio_hash(film) == audio_hash(audio)
    assert (
        len(requests) == 5
        and requests[0]["messages"][0]["content"][0]["type"] == "image_url"
    )
    assert requests[-1]["messages"][-2]["role"] == "tool"
    assert main(argv) == 0 and len(requests) == 5
    with pytest.raises(ValueError, match="Inputs or model"):
        main([*argv[:-1], "glm"])
    from omni_story.evaluation.frozen_film import judge

    with pytest.raises(ValueError, match="independent"):
        judge(
            root / "freeze.json",
            root / "reference-state.json",
            root / "misplaced-review",
        )
    from omni_story.evaluation import frozen_film

    evaluations = []

    class FixtureJudge:
        def __init__(self, dest):
            assert dest == tmp_path / "judgments"

        def call(self, kind, engine, prompt, media, limit):
            assert engine == "qwen" and len(media) == 1 and media[0].is_file()
            evaluations.append(kind)
            scores = {
                "source": {"selection": 2},
                "film": {"picture": 2, "story": None},
                "support": [{"visual_support": 1}],
            }
            return {
                "choices": [
                    {
                        "message": {"content": json.dumps(scores[kind])},
                        "finish_reason": "stop",
                    }
                ]
            }

    monkeypatch.setattr(frozen_film, "Gateway", FixtureJudge)
    dest = tmp_path / "judgments"
    for _ in range(2):
        judge(root / "freeze.json", root / "reference-state.json", dest)
    assert evaluations == ["source", "film", "support"]
    assert read(dest / "film.json")["score"]["story"] is None
    assert len(requests) == 5
    film.write_bytes(b"changed")
    with pytest.raises(ValueError, match="frozen film"):
        main(argv)
