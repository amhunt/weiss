# Native Voice Memos

`scan --voice-memos` reads `~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings/CloudRecordings.db` in SQLite read-only/query-only mode. It does not need the app to be open. A custom `--source` can point to a copied database directory. macOS may require Full Disk Access for the terminal to read the live library.

Apple's database schema is private. If required columns are missing, Weiss stops and suggests using exported files. Missing and empty local audio stays visible in the report. Private deletion flags are not interpreted: the inventory may include Recently Deleted items, but the rename adapter only acts on a unique matching row in the visible app view.

## Applying a plan

1. Listen to the report and approve the names you want.
2. Run `weiss plan`, then `weiss apply` to check the plan.
3. Open Voice Memos to **All Recordings**, with no recording in progress.
4. Run `weiss apply --yes --native-ui`.

macOS may ask to let your terminal control System Events and use Accessibility. The adapter brings Voice Memos forward, finds the recording through search, edits its title, and presses Return. Don't use the app while it runs.

This adapter is experimental and depends on the English accessibility labels and current app layout. If it can't find one unambiguous title field, it stops. Duplicate original titles are rejected even when their UUIDs differ. Resolve those manually. A custom copied database can be analyzed, but only plans from the actual live library can be applied through the native UI.

The Python wrapper checks the expected UUID/title and original file hash before changing anything. It records encoded audio payload hashes before each rename, then checks the saved title and audio payload afterward. File hashes normally change because the app rewrites title metadata. Unsupported or malformed containers are blocked. This is not a claim that every container field or decoder timing offset is unchanged.

If interrupted, rerun the same apply command. It uses the saved journal to validate and resume; unexpected changes stop the run. There's no automatic rollback of a partially completed batch. The plan preserves the exact previous titles for manual recovery.

The adapter does not write the database, rename files inside Apple's managed directory, change iCloud settings, or claim remote sync completion. Check another device if you need to confirm sync.

Apple's instructions: [rename a recording](https://support.apple.com/guide/voice-memos/edit-a-recording-vmac7e39c22e/mac) · [recordings across devices](https://support.apple.com/guide/voice-memos/see-your-recordings-on-all-your-apple-devices-vma6cc4d0571/mac).
