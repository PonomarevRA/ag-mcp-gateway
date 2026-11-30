# Gateway Keychain pilot

Run from a logged-in macOS 13+ user session with Xcode command-line tools.

```sh
python3 tools/keychain-pilot/run.py
```

Use `--report PATH` to save the result as JSON. The path must be new.

The runner builds one native helper with an embedded P-256 public key. It signs the initial client's code-directory hash with a disposable release key. On every new XPC connection, the helper validates the signed policy and asks macOS to enforce the caller's exact code hash. It also checks the caller's effective user. The client pins the helper's signature and checks one synthetic token without printing it.

During setup, the helper creates one temporary keychain and grants its own binary access to that item. Service reads disable Keychain interaction and never unlock the keychain. The runner builds the replacement client after the helper has started. It expects the replacement to fail until the release authority signs a new policy. It then checks a foreign binary with the same path and signing identifier, a tampered policy, direct Keychain access and a helper restart. macOS may report a rejection as XPC error 4097. Successful authorized reads bracket the rejection checks.

The temporary launchd job and keychain are removed after the test. The runner compares the default keychain and user search list before setup and after cleanup.

This pilot uses native test executables with system libraries. The signed policy identifies the executable; it does not authenticate external code the caller loads. Gateway 0.18.2 uses ad-hoc signing and loads its Python runtime and libraries from a separate directory. Before granting it access to live credentials, qualify a hardened, signed bundle that protects the executable and its runtime dependencies. The pilot does not establish policy freshness or revoke connections that were authenticated before a policy update.
