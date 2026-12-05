import argparse


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze and improve a PRD")
    parser.add_argument("input", type=str, help="Path to a plain-text PRD")
    args = parser.parse_args()

    with open(args.input, "r", encoding="utf-8") as source:
        prd = source.read()

    print(f"Loaded {len(prd)} characters. Configure an LLM provider before running the pipeline.")
