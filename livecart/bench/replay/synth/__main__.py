"""python -m livecart.bench.replay.synth --profile sports --seed 1 --duration-s 60 [--textured] --out DIR"""
import argparse
from pathlib import Path

from .generate import SKUS, generate


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Write the synthetic livecart test recording.")
    ap.add_argument("--profile", choices=sorted(SKUS), default="sports")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--duration-s", type=int, default=60)
    ap.add_argument("--textured", action="store_true",
                    help="textured products, some blurred for a while (P1 qualification gates)")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    for name, path in sorted(generate(args.out, args.profile, args.seed, args.duration_s, args.textured).items()):
        print(f"{name}\t{path}")


if __name__ == "__main__":
    main()
