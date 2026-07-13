import sys


def run() -> None:
    if "--bootstrap-smoke" in sys.argv[1:]:
        return
    if "--smoke-test" in sys.argv[1:]:
        # Exercise native Windows Vault read/write/delete without opening a UI
        # or touching any real Spotify account credential.
        from .auth import WindowsCredentialStore

        client_id = "00000000000000000000000000000000"
        store = WindowsCredentialStore()
        try:
            store.set(client_id, "packaged-smoke-token")
            if store.get(client_id) != "packaged-smoke-token":
                raise RuntimeError("Credential Manager smoke value did not round-trip.")
        finally:
            store.delete(client_id)
        return

    from .app import main

    main()


if __name__ == "__main__":
    run()
