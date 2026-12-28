# Campus Connect

A small working prototype for meeting students through things they want to do together. Students enter hobbies, activities, and time windows they are willing to share. The site suggests one person with a shared interest and overlapping free time. An invitation starts a conversation after the other student accepts.

Visitors can browse clubs and try an example match without signing in. They can type interests and choose a sample free time to see how a shared activity and overlapping availability would work. The preview shows no real student or schedule. An account is needed to see real matches, save a profile, invite someone, join an event space, or chat. For this class demo, a sign-in ID may be made up as long as it contains `@`; the site does not send or verify email.

In the profile, students can drag on a weekly calendar, tap a 30-minute block, or enter exact free times below it.

Visitors and signed-in students can search the public OneIllinois directory by club name or activity. Together also ranks clubs that match interests entered by a visitor or saved in a profile. Each result links to its OneIllinois page, where students can check details and request to join when membership is open. Some listings have no separate OneIllinois page and link to a name search in the official directory instead.

The bundled directory snapshot contains 1,277 public group listings as of December 28, 2026. It includes some campus departments and services, plus groups whose membership is listed as closed. Membership status can change on OneIllinois.

Students can also reconnect after an event. Someone creates an event and shares its join code. Attendees can privately choose people they would like to meet again; a connection and chat appear only when both people choose each other.

Every event also has a group chat in Messages. The creator can use it right away, and students who join with the code can see and send messages there.

Once connected through an activity invitation or an event, either student can suggest a next activity and shared time. The other sees an alert in the site and can accept the plan.

## Run locally

You need Python 3.10 or newer. No packages or API keys are required.

```bash
cd campus-connect
python3 server.py --host 127.0.0.1 --port 8766
```

Open <http://127.0.0.1:8766> in your browser. The SQLite database is saved in `data/` so accounts and messages remain after restarting the server. `data/` is ignored by Git.

## Refresh the club directory

From `campus-connect`, run `python3 sync_clubs.py` to fetch the current public OneIllinois directory and rebuild `clubs.json`. The script keeps interest tags that were added to existing listings. You can also parse a saved directory page with `python3 sync_clubs.py --html-file path/to/directory.html`. Review the updated count and run the tests before publishing changes. Together serves this bundled snapshot, so new OneIllinois listings appear after a refresh and redeploy.

## Host on Render

The repository-root `render.yaml` defines a free Python web service for this folder. Connect the repository to Render and create a Blueprint from that file. Render runs `server.py` on `0.0.0.0` using its assigned `$PORT` and checks `/api/health`. The Blueprint sets `CAMPUS_SECURE_COOKIE=1`, which adds the `Secure` flag to session cookies on the HTTPS site. The local HTTP command above does not set that flag.

Render's free service has an ephemeral filesystem. The hosted SQLite database in `data/` can reset when the service restarts or redeploys, so hosted accounts, events, and chats are temporary. The existing local `data/` folder is separate and is not uploaded; the Blueprint does not provision a paid persistent disk.

## Try the two-student flow

1. Register as one student and add a hobby or activity, such as badminton, plus a free time window.
2. Open a private browser window and register as a second student. Add the same interest and an overlapping time window.
3. Return to the first window to see the suggested person and send an invitation.
4. Accept it in the second window. Both students can then use the conversation to make plans.

## Try the meet-again flow

1. In the first account, create an event and copy its join code.
2. In the second account, join the event with that code.
   Both accounts can now open the event group chat in Messages.
3. In the first account, choose **Meet again** for the second student. The second student sees no indication of that private choice.
4. In the second account, choose **Meet again** for the first student. Both now see a connection and can chat. If their profiles share an activity and free time, the site suggests a plan for meeting again.

To try a follow-up, open a conversation, suggest an activity and time both profiles share, then accept the plan in the other account. The site shows a pending alert until that person responds.

The profile setup uses guided prompts, not a live AI model. This is a class prototype. Before broader campus use, it would need durable storage, account verification, abuse controls, and a privacy review for student information.

## Test

From the project folder, run:

```bash
python3 -m unittest -v test_server.py test_clubs.py
node --test test_club_search.cjs test_guest_flow.cjs
```

The API tests start an isolated server and temporary database. They cover matching, invitations, one-to-one and event group chat, event reconnection, follow-up plans, access control, and a case with no shared free time. The catalog and JavaScript tests cover directory integrity, club search, interest ranking, and the visitor preview. The API tests also confirm personal routes stay private for visitors. The JavaScript tests require Node.js.
