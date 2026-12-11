# Contributing

Issues and pull requests are welcome.

- Open an issue first for anything beyond a small fix, so the approach can be
  agreed before you write code.
- Keep pyjacket a single file using only the Python standard library.
- Add or update tests in `tests/`; `python -I -m unittest discover -s tests`
  must pass. Windows-specific behavior is covered by `scripts/test.ps1` in CI.
- Update `README.md` when behavior or flags change.

## License

pyjacket is licensed under the [Apache License 2.0](LICENSE). By submitting a
contribution you agree that it is licensed under the same terms (section 5 of
the license). No separate contributor agreement is needed.
