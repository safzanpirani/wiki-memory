# check = the Python tests (tests/test_parity.py included) plus the full Rust/Python parity run.
# The Rust targets need cargo (https://rustup.rs); the binaries land in rs/target/release/wiki and
# tui/target/release/wiki-tui.

.PHONY: check test parity rust rust-test tui tui-test

check: test parity

test:
	python3 -m unittest discover -s tests -v

parity:
	python3 tests/parity.py

rust:
	cd rs && cargo build --release --locked

rust-test:
	cd rs && cargo fmt --all --check && cargo clippy --all-targets --locked -- -D warnings && cargo test --locked

tui:
	cd tui && cargo build --release --locked

tui-test:
	cd tui && cargo fmt --all --check && cargo clippy --all-targets --locked -- -D warnings && cargo test --locked
