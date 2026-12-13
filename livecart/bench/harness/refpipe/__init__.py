"""Reference pipeline: replays a packaged recording through the blueprint's sampling,
dedup, vote and event state machine, with an oracle detector that reads the labels.
It gives P0 a real event log to hash; P1 swaps the oracle for the real detector."""
