# CalDavPack

A Home Assistant integration that talks CalDAV directly to iCloud and gives every iCloud calendar (your own and the ones shared with you) a real `calendar` entity.

- Read, create, edit and delete events, including recurring ones ("this event", "this and all future events", "all events").
- Works with the standard Home Assistant calendar API, so every dashboard card that can create/edit/delete events (and the built-in Calendar panel) works against it.
- Each calendar entity has `color` (from Apple Calendar), `read_only` (shared read-only calendars) and, from Configure → Calendar profiles, `kind` (`person` or `category`), `display_name`, `default_for_new_events`, `icon` and `entity_picture`.
- Login with an Apple Account email and an app-specific password. Changes made on an iPhone show up within the check interval (default 2 minutes); changes made here are written to iCloud at once.
- Nothing is sent anywhere except `caldav.icloud.com` and Apple's own `*.icloud.com` hosts, and only over an encrypted connection (https).
- A calendar that cannot be read shows as unavailable until it can be read again; the others keep working. When iCloud asks for a pause, or errors keep coming, the checks slow down.
- Not shown: events that repeat more often than daily, series that would take too long to work out (for example a daily series that began before about 1890) and events with more than 3000 single dates. They are mentioned once in the log, without their content.

See `INSTALL_DA.md` (Danish) for installation and `TESTING.md` for what has been verified. The licence is MIT, see `LICENSE`.

Limits (iCloud's own): calendars cannot be created or shared from here, replying to invitations is not supported, and iCloud does not push changes to third parties, so other devices' changes arrive by checking regularly.
