"""
Repository-root conftest (BUG-0284). Loaded for every pytest run inside this repo regardless of the working
directory or which subset of tests is selected, and it loads the default-deny network guard + test-credential
hygiene plugin (tests/_netguard.py, docs/TEST_NETWORK_POLICY.md). pytest.ini also passes `-p tests._netguard`,
and tests/conftest.py enforces it a third time.
"""
pytest_plugins = ["tests._netguard"]
