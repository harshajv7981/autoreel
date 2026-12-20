"""python -m livecart.bench.replay.package SOURCE OUT_DIR --recording-id ID --category gear|sports ..."""
import argparse
from pathlib import Path

from .packager import package


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Package a source file into the livecart corpus layout.")
    ap.add_argument("source", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--recording-id", required=True)
    ap.add_argument("--category", choices=["gear", "sports"], required=True)
    ap.add_argument("--rights-id", required=True)
    ap.add_argument("--source-kind", choices=["partner_stream", "partner_recording", "licensed_file", "public_domain",
                             "synthetic"],
                    required=True)
    ap.add_argument("--platform", choices=["twitch", "youtube", "file", "synthetic"], default="file")
    ap.add_argument("--channel")
    ap.add_argument("--chat", type=Path)
    ap.add_argument("--feed", type=Path)
    ap.add_argument("--match-id")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--reencode", dest="reencode", action="store_true", default=None)
    mode.add_argument("--copy", dest="reencode", action="store_false")
    a = ap.parse_args(argv)
    manifest = package(a.source, a.out_dir, a.recording_id, a.category, a.rights_id, a.source_kind,
                       a.platform, a.channel, a.chat, a.feed, a.match_id, a.reencode)
    print(f"{manifest['recording_id']}: {manifest['duration_ms']} ms, {manifest['frame_count']} frames, "
          f"{sum(1 for f in manifest['files'] if f.endswith('.ts'))} segments")


if __name__ == "__main__":
    main()
