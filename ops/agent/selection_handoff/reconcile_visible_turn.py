"""Reconcile an actual shortlist with source frames and original subtitle timing before publication."""

import sys
from pathlib import Path

import cv2
from action_io import checked_json, compact
from media_tools import ff, inspect, read, save, sha
from model_request import Gateway
from PIL import Image, ImageDraw
from visible_turn_search import TASK


def board(p, v, out):
    a, b = v["a"], v["b"]
    c = cv2.VideoCapture(str(p))
    fps = c.get(cv2.CAP_PROP_FPS)
    img = Image.new("RGB", (4 * 320, 4 * 214), "#252525")
    dr = ImageDraw.Draw(img)
    for i in range(16):
        t = a + (b - a) * (i + 0.3) / 16
        c.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, frame = c.read()
        assert ok
        im = Image.fromarray(frame[:, :, ::-1])
        w, h = im.size
        x = i % 4 * 320
        y = i // 4 * 214
        img.paste(im.resize((316, 155)), (x, y))
        img.paste(
            im.crop((w * 0.21, h * 0.855, w * 0.79, h * 0.99)).resize((316, 40)),
            (x, y + 155),
        )
        dr.text((x + 4, y + 196), f"{t:.2f}s", fill="white")
    c.release()
    img.save(out, quality=94)


def final(root, observation):
    g = Gateway(root)
    g.set_budget("reconcile-", 3, 64000)
    meta = {}
    pictures = []
    paths = [
        p
        for p in sorted(root.glob("s*/full-exchange.json"))
        if read(p)["read"]["confidence"] == "clear"
    ]
    for p in paths:
        row = read(p)
        code = "V" + str(len(meta) + 1)
        v = row["read"]
        base = read(p.parent / "observation.json")["observation"]
        card = p.parent / "submitted-board.jpg"
        board(Path(row["raw"]), v, card)
        pictures.append(card)
        meta[code] = {
            "id": row["id"],
            "scene": v["setting"],
            "first_read": [base["A"], base["B"]],
            "last_read": v["turns"],
            "limits": v.get("limits", ""),
        }
    former = read(root / "最终选材.json")
    # Return unresolved evidence as tool feedback. No replacement ID or preferred sequence is provided.
    q = (
        TASK
        + "这些附件按 V1 V2 等顺序，都是每个候选实际选区的逐帧小图及原字幕放大，附原始回执。第一遍仅凭摘要选了"
        + former["id"]
        + "。复核发现："
        + observation
        + '请将此作为需解决的说者矛盾，再看其他候选有没有同类误认。对每段都考虑一人说到底的可能，若初看和复看更换了角色、把多人合称为一位、或字幕问答只能靠猜就降为未证。如果面罩挡嘴但原话明确是双方才说得通的来回、人物构图和反应也支持，可以选，不要编造看见面罩下嘴动。没有就报缺。自主决定哪一段最适合，请不要指定新时点。JSON {choice:"V编号或gap",reason:"具体证据、仍有何局限"}。'
        + compact(meta)
    )
    choice = checked_json(
        g,
        "reconcile-pick",
        q,
        lambda z: z.get("choice") in set(meta) | {"gap"},
        pictures,
        limit=1700,
    )
    if choice["choice"] != "gap":
        wid = meta[choice["choice"]]["id"]
        row = next(read(p) for p in paths if read(p)["id"] == wid)
        v = row["read"]
        clip = root / "复核后GLM选择_连续原片.mp4"
        ff(
            "-ss",
            v["a"],
            "-i",
            row["raw"],
            "-t",
            v["b"] - v["a"],
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "17",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            clip,
        )
        st = inspect(clip)
        assert (
            abs(float(st[0]["duration"]) - (v["b"] - v["a"])) < 0.05
            and st[1]["codec_type"] == "audio"
        )
        choice.update(
            id=wid,
            file=clip.name,
            sha256=sha(clip),
            parent=str(row["raw"]),
            absolute=[row["absolute_start"] + v["a"], row["absolute_start"] + v["b"]],
            interval=[v["a"], v["b"]],
        )
    save(root / "复核选择.json", choice)


if __name__ == "__main__":
    final(Path(sys.argv[1]), Path(sys.argv[2]).read_text().strip())
