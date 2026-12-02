"""Run the receipt-locked stdin/stdout worker on the configured model host."""

import os


def main():
    if not os.environ.get("MONTAGE_WORKER_HOME"):
        raise SystemExit(
            "Set MONTAGE_WORKER_HOME to the remote directory containing media and receipts"
        )
    from .infrastructure.model_gateway import worker

    worker()


if __name__ == "__main__":
    main()
