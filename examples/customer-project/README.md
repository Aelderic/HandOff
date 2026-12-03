# Customer import example

The importer preserves leading zeros so that customer IDs such as `00123` and
`123` stay distinct. The team records that rule in a [decision](docs/decisions/customer-identifiers.md)
and names its regression test in the [shared configuration](.handoff/config.toml).

Run the test from this directory using Python's standard library.

```sh
python3 -m unittest tests.test_customer_ids.CustomerIDTests.test_preserves_leading_zeros
```
