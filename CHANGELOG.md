# Changes

The app reads this file to show "What's new" when an update is available.
Each version starts with a `## <version>` line; the lines under it starting with `- ` are shown.

## 1.2.29 - 2026-12-31
- New README with the logo and clearer instructions. Nothing in the app itself has changed, so there's no rush to update

## 1.2.28 - 2026-12-30
- Stalker has its own icon, in the browser tab and when added to a phone's home screen

## 1.2.27 - 2026-12-30
- Sort a user's posts, stories and lives by date, length or file size, and posts by views or likes too. The button beside it reverses the order, and the viewer's arrows follow it

## 1.2.26 - 2026-12-29
- Deleting an account can now delete their saved files too. Press Delete and tick the box; unless you do, the files are kept as before
- The Properties box shows which version of Stalker saved each post, story or live. Anything saved before this update just says "before v1.2.26"

## 1.2.25 - 2026-12-29
- The "Recount" button now lives in Settings, under Downloads

## 1.2.24 - 2026-12-29
- Trim lives: open a saved live and press "Trim" to keep only the good bits. Nothing is re-encoded, so it's quick and loses no quality. Keep several parts, joined or as separate videos, and choose whether to delete the original
- New "Recount" button beside Space used, and on the Stats tab: counts the files on disk straight away. Use it after deleting files outside the app
- The number of files saved now corrects itself too, not just the space used

## 1.2.23 - 2026-12-27
- "Missed a live" notices clear themselves 12 hours after you first see them. Change how long in Settings, or set it to 0 to keep them until you close them

## 1.2.22 - 2026-12-27
- Watch lives while they're on: press "Watch live" in the Currently LIVE box. It plays the recording as it's made, a few seconds behind, with sound. You can pause it and jump back to live
- It doesn't connect to TikTok again, so they can't see an extra viewer and the recording isn't affected

## 1.2.21 - 2026-12-25
- Missed lives: if someone was live and it wasn't recorded, their account says when, and why if it's known. Their Lives tab keeps a list
- TikTok regularly refuses every live check for a minute or so. The app now waits it out and checks everyone as soon as it answers, instead of each account waiting up to 10 minutes
- Errors fetching posts now show in the log and stay on the account until they're fixed (a working live check used to wipe them)
- Private accounts your cookies can't see say so, and accounts with no posts are no longer counted as failing

## 1.2.20 - 2026-12-23
- Logs are kept for 7 days, one file per day
- New "Download report" button in Settings and on the Logs tab: the last 24 hours, 3 days or 7 days of logs, how every account's checks are going, and a connection test, in one text file. Passwords and cookies are left out
- The log has an hourly summary of how many checks worked and failed

## 1.2.19 - 2026-12-23
- Fixed live checks failing for every account ("room info HTTP 403"): TikTok changed what it expects from the request
- The Status box now says so if live checks stop working for everyone
- When live checks fail they're tried again at least every 10 minutes, instead of waiting up to 6 hours

## 1.2.18 - 2026-12-23
- When TikTok briefly fails to send someone's posts, it tries again a few minutes later and only shows an error if that fails too
- Errors about posts are in plain English, without the account's long internal ID
- Error messages on the accounts list no longer get cut off before the useful part

## 1.2.17 - 2026-12-21
- No more error when a live ends (or hasn't quite started) just as recording begins - it checks whether it's over, and only reports a problem if it keeps happening
- When a live can't be recorded, the error now gives the real reason instead of "ffmpeg exited with code 8"

## 1.2.16 - 2026-12-18
- The top right now shows how much storage your downloads use, next to the free space

## 1.2.15 - 2026-12-17
- Fixed accounts being reported as deleted or banned when TikTok only hides their profile from logged-out visitors

## 1.2.14 - 2026-12-17
- Tidier categories: a small tag next to the name instead of a menu on every row, and tabs along the top of the list
- Click a tag to change it; hover over an account without one to add it
- Renaming and removing a category are now under Edit, at the end of the tabs

## 1.2.13 - 2026-12-15
- Pin accounts: click the star next to a name to keep it at the top of the list
- Categories: put accounts in groups of your own and filter the list by them
- Choose a category when adding accounts, so a whole pasted list can go straight into one

## 1.2.12 - 2026-12-15
- Accounts you've just added show in a "Just added" box on the left for two minutes, with how they're getting on, then it disappears

## 1.2.11 - 2026-12-15
- Paste a whole list of usernames into Add account, one per line - no commas needed
- Adding a list now says how many you were already watching

## 1.2.10 - 2026-12-13
- Each account's page has a new Settings tab next to Info, with everything for that account in one place: pause or resume, what to download, video history, live recording quality, and removing the account
- The Overview box is back to just the stats

## 1.2.9 - 2026-12-13
- Choose the quality lives are recorded at in Settings: best available, 1080p, 720p, 480p or 360p - 720p is roughly half the size
- Set a different quality for one account on its page
- If a live isn't offered that low, the lowest available quality is recorded instead
- The quality shown for a live is now accurate (some 720p lives were labelled "source")

## 1.2.8 - 2026-12-12
- Follows accounts that change their username: the account, its download folder and everything saved move to the new name automatically
- The accounts list shows "was @oldname" for two weeks, and the Info tab keeps a username history
- Adding someone again under their new name merges the two instead of watching them twice; adding an old name tells you who it is now
- Old links to an account's page still work after a rename
- Accounts that have been deleted or banned now say so, instead of a vague "not found"
- Fewer stray "room info HTTP 403" errors: a live check TikTok turns away is retried once, and an account only shows an error if two checks in a row fail

## 1.2.7 - 2026-12-12
- Sort the account list: latest upload, latest post, story or live, most posts, stories or lives, most space used, recently added, or by name
- One click reverses the order, and your choice is remembered
- The number you're sorting by is highlighted on each account

## 1.2.6 - 2026-12-12
- New Appearance settings: use your own picture as a tiled (or full-screen) background, or a plain colour
- Pick a colour scheme for the title bars and headings, from presets or any colour you like
- Choose the page width, thumbnail size, and whether the title has its rainbow
- Changes preview straight away, and Reset to default puts it all back

## 1.2.5 - 2026-12-12
- The viewer's back and next buttons stay in one place, whatever shape the photo or video is
- Properties sits at the far right, with the viewer kept in the middle
- Safer login: the example password is refused, 10 wrong tries locks out for 15 minutes, and changing the password logs everyone out (you'll need to log in once after updating)
- Other sites can't press buttons in the app through your browser or show it inside their pages

## 1.2.4 - 2026-12-12
- Properties window beside the viewer: file name, size, length, resolution, codecs, bitrates and more (press I)
- Stats page shows what your files are made of: video codec, resolution, frame rate, sound and file types
- Older files get their codec details filled in slowly in the background
- Memory limit raised to 1 GB in the example compose files (Unraid: change mem_limit to 1g in yours)

## 1.2.3 - 2026-12-11
- New Info tab on each account: their bio, link, followers, following and likes
- Bios are checked once a day, and every change is kept in a bio history (display names too)
- The Info tab shows NEW when someone changed their bio in the last week

## 1.2.2 - 2026-12-11
- Photo slideshows that older versions saved as just their sound now get their photos too, a few per check
- Slideshows play their sound in the viewer while you look through the photos
- Sound-only posts show a player instead of "No preview"

## 1.2.1 - 2026-12-10
- The video viewer shows the post's caption, with #tags and @names you can click
- Views, likes, comments and shares are kept from when each post was saved
- Posts saved before this get their caption from TikTok the first time you open them
- Captions of deleted posts are tidied away automatically

## 1.2.0 - 2026-12-10
- Tells you when a new version is out, with a little update box in the corner
- Records 18+ lives that TikTok's video server refused, and says why if it still can't
- New accounts stay at the top of the list until their first checks finish
- Account pages scroll through the whole history instead of pages 1, 2, 3
- Set how many posts to keep for each account on its page
- Click a username for a page of their saved videos, with a player and delete
- Accounts are sorted by their newest post or story
- Buttons and tick boxes update the list in place, without the page jumping

## 1.1
- "Currently LIVE" box, stats page, holiday themes, backups and profile pictures
