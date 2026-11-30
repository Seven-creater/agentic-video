from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json, subprocess as sp, os, shlex, tarfile
import sys

root = Path(sys.argv[1])
items = json.loads((root / "pool-map.json").read_text())
code = """import os,sys,subprocess as sp,json,tarfile,tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
items=json.load(sys.stdin)
with tempfile.TemporaryDirectory() as td:
 def extract(kv):
  key,v=kv
  proc=sp.run(['ffmpeg','-nostdin','-v','error','-ss',str(v['start']),'-threads','2','-i',v['source'],'-an','-map','0:v:0','-vf','fps=30,scale=1280:720','-filter_threads','1','-frames:v',str(v['frames']),'-crf','16','-threads','2','-preset','veryfast','-c:v','libx264','-pix_fmt','yuv420p',str(Path(td)/(key+'.mp4'))],check=True)
 with ThreadPoolExecutor(3) as pool:list(pool.map(extract,items.items()))
 with tarfile.open(fileobj=sys.stdout.buffer,mode='w|') as tar:
  for key in items:tar.add(Path(td)/(key+'.mp4'),arcname=key+'.mp4')
"""
if not (root / ("raw/" + list(items)[-1] + ".mp4")).exists():
    with (root / "raw.tar").open("wb") as f:
        sp.run(
            [os.environ["MONTAGE_SSH"], "python3 -c " + shlex.quote(code)],
            input=json.dumps(items).encode(),
            stdout=f,
            check=True,
        )
    (root / "raw").mkdir(exist_ok=True)
    with tarfile.open(root / "raw.tar") as t:
        for key in items:
            (root / "raw" / (key + ".mp4")).write_bytes(
                t.extractfile(key + ".mp4").read()
            )
    print("full size windows received", flush=True)

from pathlib import Path
import json, subprocess as sp, sys, shutil
import cv2, numpy as np
from media_tools import read, inspect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finish_frozen_picture import caption_rectangles as anchor


def glyph(roi):
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    hi = cv2.morphologyEx(
        gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    )
    lo = cv2.erode(gray, np.ones((7, 7), np.uint8))
    chroma = roi.max(2).astype("int16") - roi.min(2)
    core = (
        np.uint8(
            (hi > 24)
            & (gray > 135)
            & ((gray.astype("int16") - lo) > 48)
            & (chroma < 68)
        )
        * 255
    )
    return cv2.dilate(core, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)))


root = Path(sys.argv[1])
pool = root / "pool"
pool.mkdir(exist_ok=True)
items = read(root / "pool-map.json")
helper = root / "captions"
if not helper.is_file():
    sp.run(
        [
            "swiftc",
            str(Path(__file__).resolve().parents[1] / "subtitle_boxes.swift"),
            "-o",
            str(helper),
        ],
        check=True,
    )


def clean(k):
    src = root / "raw" / (k + ".mp4")
    out = pool / (k + ".mp4")
    if out.exists() and (pool / (k + ".done")).exists():
        return
    ocrfile = pool / (k + ".ocr.json")
    if not ocrfile.exists():
        sp.run([helper, src, ocrfile], check=True, stdout=sp.DEVNULL)
    rects = {int(i): anchor(v) for i, v in read(ocrfile).items()}
    if any(rects.values()):
        cap = cv2.VideoCapture(str(src))
        enc = sp.Popen(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgr24",
                "-s",
                "1280x720",
                "-r",
                "30",
                "-i",
                "-",
                "-an",
                "-c:v",
                "libx264",
                "-crf",
                "16",
                "-preset",
                "veryfast",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
                str(out),
            ],
            stdin=sp.PIPE,
        )
        for i in range(items[k]["frames"]):
            ok, im = cap.read()
            assert ok, (k, i)
            boxes = [b for j in range(max(0, i - 5), i + 6) for b in rects.get(j, ())]
            if boxes:
                roi = im[578:712]
                area = np.zeros((134, 1280), np.uint8)
                for x, y, u, v in boxes:
                    area[
                        max(0, int(y * 720) - 578) : max(0, int(v * 720) - 577),
                        int(x * 1280) : int(u * 1280) + 1,
                    ] = 255
                mask = cv2.bitwise_and(area, glyph(roi))
                if mask.any():
                    x, y, w, h = cv2.boundingRect(mask)
                    l = max(0, x - 8)
                    r = min(1280, x + w + 8)
                    a = max(0, y - 7)
                    b = min(134, y + h + 7)
                    roi[a:b, l:r] = cv2.inpaint(
                        roi[a:b, l:r], mask[a:b, l:r], 4, cv2.INPAINT_TELEA
                    )
            enc.stdin.write(im.tobytes())
        cap.release()
        enc.stdin.close()
        assert enc.wait() == 0
    else:
        shutil.copyfile(src, out)
    st = inspect(out)[0]
    assert (int(st["nb_frames"]), st["width"], st["height"]) == (
        items[k]["frames"],
        1280,
        720,
    )
    (pool / (k + ".done")).touch()


with ThreadPoolExecutor(3) as ex:
    list(ex.map(clean, items))
