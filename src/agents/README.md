

## testing

- `tests/` — pytest suite. `pytest` with no args runs it. Files here are
  collected, so keep them named `test_*.py` and import-safe.
- `manual/` — scripts you drive by hand over stdio against a real server.
  Nothing here is collected by pytest, and some of it does real work
  (screenshots, remote model inference). Move scripts here rather than
  adding them to `tests/`.

```sh


# test init + list tools works over STDIO
./manual/tools_list_subagents.fish


```
