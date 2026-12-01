# TV Thing API and tuner ownership

The supported integration surface is `/api/v1`; discover it with GET
`api/v1` and download its core control contract at `api/v1/openapi.json`.
Existing unversioned endpoints and fields remain compatible. Additional JSON
fields may appear; clients must ignore fields they do not understand.

## Addressing and streams

Configure an application base ending in `/`: `http://viviserv/tv/` through
Apache, or `http://127.0.0.1:8080/` directly. Two prefixes are private to the host and
answer **404** through either base: `/feed/v1/`, the feed's API to control, and
`/internal/`, control's to the feed. Resolve `stream.playback[].url`
against that base, **not against the API endpoint**. Legacy `playlist_path`
remains root-relative for old direct clients. Never hard-code MediaMTX ports
or manufacture a playlist URL from a channel identifier.

Digital and analog are independent lanes, each with a shared channel and
quality. Reading a playlist does not tune, reserve, or release a tuner.
A lane URL follows that lane through channel changes. It is not a permanent
URL for the channel selected at the time it was obtained.

Each lane's `stream` retains `id`, `active`, `ready`, `playlist_path`, and
`health`, and adds:

* `generation`: alias of `id`; changes when the encoder generation changes.
* `state`: `idle`, `tuning`, `buffering`, `ready`, `navigating` (Roku only), or
  `failed`.
* `error`: null or an object with `code` and `message`.
* `playback`: available protocol/URL/content-type descriptors; currently HLS.
* `shared`: true.

`ready` means the current generation has a fresh playlist referencing complete
media files and no reported failure. It does not mean a particular browser
has downloaded or decoded enough media. The browser separately waits for a
1.8-second continuous buffer before automatic playback. Startup uses four
playlist segments. LIVE is displayed after playback starts, not after parsing
a manifest. Pause is local; resume returns to the live position. There is no
DVR timeline.

## Channel numbers

Every catalog item carries its TV Thing channel number: the antenna
(`/api/v1/sources/digital`), each Roku source (`/api/v1/sources/{source}`) and
the guide's channels (`/api/v1/guide`) add

* `tv_number`: the channel's number in the lineup (an integer);
* `tv_name`: its name there (usually the item's own `name`);
* `tv_section`: the lineup-card heading it sits under.

They are absent when the server's `lineup.json` is unusable. Identity is
unchanged: tune and record by `channel_id` (or the antenna `number`) as before,
never by `tv_number`. A day's games are numbered per date, so a game's number
belongs to the date it was listed for. A games day turns at 03:00 Eastern, not
at midnight: until then a `date` left out means the night before, so its late
games keep their numbers until they are over.

`GET /api/v1/sources` adds `lineup`: `{path, sections, house, slides}`, where
`house` lists VizelVision's numbers and `slides` the station's slide channels,
each with `channel_id`, `page_path` (the page that plays it in a browser,
relative to the UI), `data_path`, and `stream_path`: the same slides as live
HLS for players that only take streams, such as a Roku. Channel 6 is the
Sports Guide (`channel_id` `sports-guide`); channel 197 is Cairo Radio
(`cairo-radio`), whose page plays its video and whose `data_path` is null. `internet` lists the
internet streams (see below), each with `channel_id`, `name`, `note` and
`stream_path`.

`GET /stream/sports-guide/index.m3u8` starts its video if it is not running
and answers once the first two segments are written (about 2 s), or **503**
with `Retry-After: 2` if they are not within 8 s. It takes no tuner and no
lock: everyone shares one stream. 1280x720 at 30 fps, H.264 High@4.0
(BT.709) with a silent AAC track, 2 s segments, about 0.6 Mbit/s. It stops
60 s after the last request for its playlist or a segment.
The web-basic service makes it (`web_basic.py`); split, `GET /api/v1/status`
asks web-basic, and when web-basic does not answer, each slide channel reports
`running: false` with `unavailable` saying why. `GET /api/v1/status` reports it under `slides["sports-guide"]`: `running`,
`ready`, `generation` (the segment names' id), `playlist_path`,
`idle_seconds`, `seconds_since_demand`, `starts`, `resting` (it died three
times in a minute and waits one before trying again), `last_stop` and
`last_error`. `GET /api/v1/lineup[?date=YYYY-MM-DD]`
returns the whole lineup in number order: VizelVision, the slide channels
(`kind: "slides"`), the internet streams (`kind: "internet"`, `source_id`
`internet`, with `stream_path`), every antenna channel and every Roku catalog item, each
with `kind`, `source_id`, `channel_id` and (for games) `date`. A Roku catalog
that could not be read is named in `errors` and left out.

`GET /api/v1/channels[?date=YYYY-MM-DD]` is the same channels in the same
order, each in one shape whatever carries it (`channels.py`'s `Channel`),
beside `date`, `sections`, `errors` and `lineup_error` as above:

* `id`: `source/channel`, as `lineup.json` keys it (`digital/22.4`,
  `youtube-tv/NBC`, `internet/pentulive`, `vizelvision/sports-guide`, a game's
  `mlb/<game id>`). It never holds a TV Thing number. VizelVision itself is
  `vizelvision` at each number it holds (0 and 70), the only id that repeats;
* `source_id` and `channel_id`: what a tune or a recording names;
* `number`, `name`, `section`: its TV Thing number, name and lineup heading;
* `kind`: `digital`, `roku`, `internet`, `vizelvision` or `slides`;
* `lane`: the feed lane that plays it (`digital`, `roku`), or null for a
  relay, a slide channel or the station; `node`: the feed that makes its
  stream (null for the station's);
* `network`, `market`: the broadcast network it carries and whose station it
  is (`dc`, `lansing`), from `networks.json`; null otherwise;
* `tune`: the `POST /api/v1/tune` body that plays it (a game's carries its
  `date`), or null for a channel played by opening its `stream`;
* `stream`: its playlist (a lane's carries whatever the lane was last tuned to);
* `listings`: its row's key in `/api/v1/guide` (`22.4`, `youtube-tv/NBC`,
  `games/<number>`, `internet/cabride`, `vizelvision/0`), or null;
* `detail`: what its kind adds: an antenna channel's `source_name`,
  `antenna_number` and `rf_channel`; a game's `date`, `start_time`, `state`,
  `status` and `playable`; a stream's `note`; a slide channel's `page_path` and
  `data_path`.

`GET /api/v1/sources` links it as `channels_path`.

`GET /api/v1/sports-guide` is the Sports Guide's listings: today's games
(Eastern, the day turning at 03:00) that can be watched here, as
`sports: [{sport, games}]` in a fixed order (Football, Baseball, Basketball,
Hockey, Soccer), each sport's games by
start time. A game has `league`, `tag`, `start` (Unix seconds, null when the
time is to be announced, with `time_tbd`), `live`, `title` ("Away at Home"),
`away`, `home`, `network` and `tv_number`: the broadcaster's lineup channel
when one carries it nationally (`via: "channel"`; a network's DC antenna
station), else a game source's Live Sports number, with `network` naming the
service and `via` the source id. On a box with no Roku lane, only the games on
the antenna's networks and the internet streams are listed. Finished games are
left out; before 06:00 the night's games still on stay in. `errors` names the schedules that did not
answer (by `league` or `source_id`, and `date`); `available` is false when
nothing could be read. The response is cached for a minute.

### Internet streams

`internet_streams.json` lists live streams from the web; each is a channel
keyed `internet/<id>` in `lineup.json`. Channel 29 is Pentulive, Yle Areena's
puppy cam (`pentulive`). `GET /stream/internet/{id}/index.m3u8` relays the
stream: its renditions as `{n}.m3u8` and their segments as `{n}/{path}`, all in
that namespace, so the URL stays the same while the upstream one (and its CDN
token) changes underneath. A live media playlist is cut to its last 120 s. The
segments are relayed too: Yle's CDN ties a segment token to the headers that
fetched its playlist, so a client cannot fetch them itself. It takes no tuner,
no lock and no encoder, and any number of players (VizelVision included) may
use it. Errors are JSON: **404** for an unknown stream or rendition, **503** when
the programme is not live, **502** when upstream fails, **403** when Yle
refuses to play it here.

When TV Thing runs as two services (the feed and control, INVARIANTS.md), the feed
relays and control looks up the URL. The feed asks control's
`GET /internal/internet/{id}/resolve` (`{"url": ...}`, or control's error and
status) and keeps the last good URL while control is down. A stream no one has
played since the feed started answers **503** until control is back. A fixed
`url` stream is read from the file and never asked for.

A stream may name a listings URL as `guide`: JSON `{"events": [{"start", "duration",
"title", "description"}]}` (Unix seconds). TV Thing reads it at most once a minute
(5 s timeout) and lists the stream in the programme guide (below). When it fails, the
last good listings stand in for 15 minutes. Channel 1, Trains (`cabride`, the stream Cab Ride), is one:
hazel's `cabride.service` on `127.0.0.1:8791` plays train cab rides only while watched
and publishes its schedule at `/guide.json`.

### Inputs

`GET /api/v1/inputs` is what feeds the dial besides the lanes, for the Inputs page
(`inputs.html`). Read-only; it starts nothing. The tuners and the Roku capture are
`/api/v1/status`'s `frontends` and `lanes`, so a new tuner appears there and on the page
once the feed reports it.

* `services`: the feed, control and web-basic, each with `id`, `unit`, `url`, `role`,
  `answering` (control's view: the feed answered its last read; web-basic answered its
  status; null when control cannot tell) and `systemd`, null for a unit systemd does not
  know, else `state`, `sub_state`, `since` (Unix seconds), `restarts`, `pid`,
  `memory_bytes`, `memory_max_bytes`, `cpu_seconds` (CPU time used so far),
  `cpu_quota_percent`, `tasks` and `read_at`. systemd is read at most every five seconds;
  a CPU rate is the change in `cpu_seconds` between two reads over the change in `read_at`.
* `web`: the web streams on the dial in number order -- the house channel (`vizelvision`),
  the slide channels (`slides`) and the internet relays (`internet`) -- each with `id`,
  `number`, `name`, `kind`, `stream`, `note`, `origin` (`internal`: made here or on the
  LAN; `external`: from the web), `service` (who makes it: `vizelvision`, `web-basic` or
  `feed`), `upstream` (where its playlist comes from, a host, never a URL with its
  tokens) and `status` (a slide channel's, as `slides` in `/api/v1/status`). A relay adds
  `resolver` and `listings` (it publishes a guide); a slide channel adds `page`.
* `disks`: free space where the streams, the web streams and the recordings are written,
  one entry a filesystem: `names`, `paths`, `free_bytes`, `total_bytes`.

### Config

`GET /api/v1/config` is this host's settings and hardware, for the Config page
(`config.html`, `host_config.py`). Read-only; it opens no device.

* `node`, `node_role` (`primary` or `second`), `process_role` (`all`, `control`),
  `feed_json` (`path`, and the `node` it describes), `file` (`path`, `exists`,
  `saved_at`, `problems`: entries of the settings file that were left out).
* `settings`: one per setting, in page order, each with `id`, `label`, `help`, `choices`
  (empty for free text), `default`, `services` (who reads it, at start), `saved` (the
  file's value, or null), `effective`, `source` (`environment`, `file` or `auto`),
  `reason`, `environment` (the units whose `Environment=` sets it: `service`, `unit`,
  `name`, `value`), `editable` (false when one does) and `waiting_for` (services that
  started before the file last changed it).
* `restart`: the services a saved change waits for, each with `unit`, `command` and
  `note` (what restarting it drops).
* `roku_lane` (`config`, `configured`, `running`) and `hardware` (`hostname`, `system`,
  `dvb`, `video`, `roku_capture`, `gpus`, `encoders`, `tools`).

`POST /api/v1/config` with `{"settings": {"<id>": "<value>"}}` saves them; `"auto"` (or
null, or the setting's `default`) takes one back out of the file. Every value is checked
first, and a setting a unit's environment sets is refused: nothing is saved unless all
are good (400, `invalid_settings`, with `fields`). It answers as GET does. Nothing running
changes until its service restarts.

### Tuner pool

Two nodes (viviserv and viviserv2) run the same channel plan and pool their digital
tuners (`tuner_pool.py`, `peers.py`). Each node's `peer_host` setting (Config) names the
other's front door. Each node keeps its own tuners and locks; neither commands the other's
feed. A peer's stream reaches a viewer through the viewer's own node, at `/stream/peer/`
(the front door sends it to web-basic, which relays the peer's `/stream/` with its segments
fetched ahead, `hls_relay.py`; every stream alike, tuner, internet or slide channel). A
media playlist there leaves out its newest segments (two at most) until they have arrived,
and starts the player at most half its length back (`#EXT-X-START`).

`GET /api/v1/tuners` (`?local=1`: this node's own only, what a peer reads) is
`{node, peer: {url, node, reachable, error} | null, tuners, summary: {total, reachable,
available}}`. Each tuner is `{id: "<node>:<lane>", node, lane, kind, name, local, reachable,
state, selection, quality, lock, scanning, available, rf_channels, tsids, unscanned, stream: {id, state,
active, ready, error, playlist_path, playback, revision}}`. A peer's tuner has `local:
false` and its `playlist_path` under `/stream/peer/`. `available` means a change may take
it: known, unlocked, not scanning. A peer that has not answered for 6 s reads every tuner
`reachable: false`, `state: "unknown"`, never available. `rf_channels` is what the node's
antenna got at its scans (`state/reception.json`), and `tsids` (`{"<rf>": tsid}`) the
station's transport stream ID heard on each. Never scanned, the primary's `rf_channels` is
null (taken to get its whole plan) and a second node's is `[]` with `unscanned: true`: it
plays nothing for anyone until it is rescanned, since its antenna may be in another city.

A tuner gets a channel when its node received the channel's `rf_channel` and, where both
the plan row (`channels.json`'s `tsid`) and the reception have a TSID for it, the same
TSID. The FCC gives each station its own TSID nationwide, so RF and TSID together name one
station: a node elsewhere that hears another station on RF 9 never plays WUSA. Where either
TSID is missing, the RF channel alone decides. `scripts/backfill_tsid.py` adds TSIDs to the
plan's rows off the air without a rescan (production stopped). `GET /api/v1/status` carries the same `tuners`, `tuners_available`
and `peer`; its `lanes` stay this node's own.

A digital `POST /api/v1/tune` goes through the pool. It takes a tuner already playing the
channel (watching along, even a locked one), else an unlocked tuner of this node's, else
an unlocked one of the peer's whose antenna gets the channel's station. The response adds
`tuner`, `node` and `relayed`; on a relay, `lane` is the tuner id and `stream.playlist_path`
is under `/stream/peer/`. A tune stays on this node, as before the pool, when it carries
this node's lock `token`, `override: true` without a `tuner`, or `local_only: true` (what
a node sends its peer, so a tune never bounces back). `tuner: "<id>"` asks for that tuner
alone. Every tuner locked is 423 `locked` with the `lock` and `tuner` of one of them and
all `tuners`. No antenna that gets the station is 409 `not_received`, naming any node never scanned. A peer that stops answering
mid-tune is 503 `peer_unavailable`.

A relayed tune is watched for up to 3 s (`TV_THING_RELAY_CONFIRM_SECONDS`) before it is
answered, by reading the peer's own listing every half second: a stream that turns ready
or is still running lives. One the peer drops (its stream stops, fails or errs on two
readings in a row) marks that tuner `failing: {reason, seconds_remaining}` in this node's
listings for 10 minutes (`TV_THING_FAILING_TUNER_SECONDS`), and the tune goes to the next
tuner, as if the failing one were not there. Nothing else to play it on is 503
`tuner_failed`, naming the `tuner`. A failing tuner stays `available`, but the pool takes it
only when no other tuner can play the channel. Its mark ends as soon as it is seen playing
healthily. A tune that names its `tuner` is never moved. (On 2026-11-10 viviserv2's tuner A
dropped every tune within a second, with no error, yet read free.)

Locks: `POST /api/v1/tuner/lock` and `/release` with `lane: "<peer node>:digital"` are the
peer's own lock calls. The peer issues and checks the token, and the response's `lock.lane`
is the tuner id. This node's own tuner id is its lane. `GET /api/v1/tuner/lock` adds `pool`:
each tuner's lock by tuner id.

A second node's rescan writes only its reception: the plan (`channels.json`, tracked) is
the primary's, and its rescan writes both.

**Markets** (one dial across cities). Each box has a `market` (Config; a short name); the home
market is the primary's, which a second node learns from the primary's plan. Auto is `dc` on the
primary. On a second node it comes from its last scan (`state/reception.json` keeps each RF
channel's TSID and PSIP names): the primary's market while it hears one of the primary's
stations, else the market whose call signs it heard (`networks.json`), else the node's name. A
rescan decides it again before saving its plan, and its `done` event carries `market`.
A box in the home market tunes from the tracked `channels.json`; a box in another market owns
its market's plan, `state/channels.json`, which its rescans write. `GET /api/v1/plan` is this
box's own antenna's channels as its dial numbers them: `{node, market, primary, revision,
rows}`, each row a plan row with its lineup `key` and `tv_number`/`tv_name`/`tv_section`.
`/api/v1/tuners` carries `market` and `plan_revision` at the top level and `market` on each
tuner; a peer reads the plan again when `plan_revision` changes, and at least every minute,
and keeps the last one in `state/peer_plan.json`. The dial's antenna channels are the home
market's, keyed `digital/<number>` with their ids as always, then each other market's that the
home market does not carry (one station, by TSID and service ID, is one channel), keyed
`digital@<market>/<number>`, with `channel_id` `<market>/<id>`, `market` and `node` (its
owner), numbered by the owner (the section whose `new` names `digital@<market>`, such as
Michigan extras for `digital@lansing`, then lineup.json's `digital@*` section, 430-449), and no
`stream` or `listings` here yet. Only a tuner in a channel's market plays it:
another market's channel is relayed from its owner's tuners. A box's own tuners tune only its
own plan's channels; anything else is 404 there.

A box with a second DVB adapter has **tuner B**, lane `digital-b` (Config's `tuner_b`; auto:
the first adapter besides the digital tuner's), playlist `tunerb.m3u8`. It is in `lanes`,
`frontends` and `tuners` like any lane, and is tuned with `tuner: "<node>:digital-b"` or by the
pool. It is live only: no recording taps, not the always-on channel, never `live.m3u8`, and the
scan, the guide read and the DX meter stay on tuner A. Each lane's feed state carries
`fetched_at`, when a player last fetched one of its segments; control stops an unlocked tuner
B nobody has fetched for `TV_THING_EXTRA_TUNER_IDLE_SECONDS` (300). The pool prefers an idle
tuner of this box's to a running one, so a stopped tuner B takes the next tune here before
tuner A is retuned.

One channel occupies one tuner: a tune for a channel any pool tuner already plays healthily
joins that stream (the response's `stream_reused`), whichever box asked. Two tuners carry the
same channel only when asked for: a `tuner` named, an `override`, a lock holder's own tune.

Each tuner has a signal grade (`signal_health.py`). Every 5 s control samples each of its
box's playing tuners' frontends, read-only; a sample is errored when it is not locked or
reports uncorrected blocks. The errored share of the last 24 samples, with at least 6, is
`good` (10% or less), `fair` or `poor` (30% or more). A tuner carries `signal`, `{rf, verdict,
errored, samples}` for what it plays (`verdict` null until 6 samples), or null when idle; and
`health`, `{"<rf>": verdict}`, its box's last verdict on each RF channel (in
`state/signal_health.json`, forgotten after 14 days). SNR is not used: the two boxes' drivers
scale it differently. The pool ranks good and unmeasured alike, before fair, before poor, and
only then this box's before the peer's: with both healthy a tune stays here, and a station
this antenna plays poorly goes to a tuner that plays it well. A channel playing on a fair or
poor tuner moves to a better available one (that tune's tuner is new, `stream_reused` false):
"healthily" above means this. The Watch page, when the tuner it plays reads `poor` and another
available tuner grades better, tunes the same channel again (at most every two minutes), and
the pool moves it. A locked tuner is never moved, so VizelVision's tune stays where it is.

A stream also has to keep its sound with its picture (`av_skew.py`). Every 5 s control reads
each running digital lane's newest segment for its first video and audio timestamps. A
tuner's `stream` carries the last reading, `av_skew_seconds` (video minus audio: positive
when the sound runs behind), and `av_skewed`, which is true after three readings in a row more
than 1 s apart. A skewed stream is not playing its channel healthily. The pool does not
watch along with it, and a tune for its channel starts a fresh encode (`stream_reused`
false) instead of handing it out. VizelVision's master refuses any feed whose tracks are
more than 1 s apart.

#### The station survey

Once an hour, at 20 past, a box with the `survey` setting on (Config; auto: on on a second
node, off on the primary) sweeps RF 2-36 on a tuner nobody is using and writes down what it
heard (`station_survey.py`), in `state/survey/<YYYY-MM>.jsonl`, one line per sweep. The plan
and the reception never change because of it: it is data on how steady each station is here,
and on the distant ones that come through now and then.

It takes tuner B while it is stopped, else a running tuner no player has fetched a segment of
for five minutes (the pool's own wait before it stops an idle tuner B); never a locked one. Taking tuner A stops its always-on stream for the sweep
(two to three minutes; `busy_reason` says "Station survey in progress"), and the keeper starts
it again after. A tuner under survey reads `surveying: true` in `/api/v1/tuners`, still
`available`, and the pool takes it only when no other tuner can play the channel. A tune, a
lock, a recording, a band scan, the DX meter and the guide read each take the tuner back: the
survey stops before its next RF channel (a few seconds at most). With every tuner watched or
locked, or once its tuner was taken back, it tries again every ten minutes from the RF channel
it stopped at, until the next hour's sweep.

Each RF channel that locks is tuned twice: once for its VCT (names, numbers, TSID), then for
4 s of samples. A sweep's line: `{node, market, lane, reason, started_at, elapsed_seconds,
planned, complete, stopped, channels}`, each channel `{rf, locked, tsid, lock_ratio (the
share of the 4 s that held lock), signal_percent and snr_db ({min, max, mean}),
uncorrected_blocks (null where the driver has no counter), names [{number, name}]}`, or, not
locked, `{rf, locked: false, signal_percent?, snr_db?}` (left out when its SNR is above 50 dB: viviserv2's
driver answers 455.7 dB with no lock).

* `GET /api/v1/survey?days=7&history=0|1`: `{enabled, setting, status (running, lane,
  rf_channel, last_started_at, last_finished_at, last_complete, last_stopped, last_skipped_at,
  last_skip_reason, next_at), surveys, first_at, last_at, latest, stations}`, with every
  sweep in `history` when asked. `stations`: each RF channel that locked at least once in the
  window, best first: `{rf, scanned, locked, lock_share, steady_share (of its locks, the
  share that held for the whole 4 s), tsid, names, first_locked_at, last_locked_at, snr_db,
  signal_percent, in_plan}` (`in_plan`: the last rescan kept it; one that is not is a DX catch
  the plan lacks). SNR is each box's own driver's scale.
* `POST /api/v1/survey/run`: sweep now, 202 `{started, lane}`, or 409 saying why no tuner is
  free (also on a box with the setting off, for a one-off).

Each box has a `location` (Config, or the Inputs page's Set location): a short name for where
it is, read on every use, so it waits for no restart. It is in `/api/v1/inputs`, in
`/api/v1/tuners` (top level and on each tuner) and in `peer.location`. `POST
/api/v1/location {"location": "<name>", "node"?: "<node>"}` saves it ("" clears it); naming
the peer's node saves it on the peer, which answers. `GET /api/v1/peer/inputs` is the peer's
`status`, `inputs`, `health`, `roku` and (while its antenna lane streams) `signal`, read now
through its front door, with `peer` and `relay_prefix` (`/stream/peer/`, where its streams
play here). One that does not answer is null; no peer is 404 `no_peer`, a silent one 503.

## Integration flow

1. GET `api/v1/sources/digital` (or `sources/cable`) and select an item.
2. POST `api/v1/tuner/lock` with `lane`, a descriptive `owner`, and
   `duration_seconds`. Use `until: "duration"` explicitly or omit it.
   Successful acquisition returns a private `token`, `lock.expires_at`,
   `truncated`, and `max_seconds`. Check the actual granted expiry.
3. POST `api/v1/tune` with `source`, selection, `quality`, and that token.
   Acquisition does **not** tune. `channel_id` on a lock is descriptive
   metadata (or the guide lookup for `program_end`), not a tuning instruction.
4. Save the response's `lane` and `stream.id`. Poll GET `api/v1/status` and
   examine `lanes[that_lane].stream`. Wait for the same generation and
   `ready: true`. Fail promptly on `state: "failed"`; use a bounded timeout.
   If the generation changes, rediscover the lane and verify its selection
   and lock ownership before consuming it: recovery may create a generation,
   but another operator may also have deliberately overridden the lock.
5. Consume a returned playback URL. Continue monitoring status during use.
6. Renew by POSTing the same lock endpoint with the same lane, owner, token,
   and duration. Renew well before expiry (for example halfway through the
   granted duration), respecting the returned expiry on every renewal.
7. In cleanup, POST `api/v1/tuner/lock/release` with lane and token. Release
   leaves always-on playback running. Closing a player does not stop a tuner.

Example tune body after acquiring a digital lock:

```json
{"source":"digital","channel_id":"<discovered-id>","quality":"medium","token":"<private-lock-token>"}
```

For analog use `source: "cable"` and `channel: 3` instead of `channel_id`.
Persist tokens securely if the program needs to renew after its own restart;
public status never includes them. TV Thing persists unexpired locks across
its restart. Expired locks confer no ownership; acquire again before tuning.

## Concurrency, retries, and errors

* A conflicting owner receives HTTP 423 and a public `lock` summary. Versioned
  tune errors use `error.code` and `error.message`, including `locked`.
* Tuning checks ownership again under the same mutex used by lock acquisition.
  Scans and guide refresh cannot take a locked tuner. A digital lock request
  during an active scan/guide refresh returns 409; retry later with backoff.
* Same channel and quality on a running, healthy lane (including its initial
  buffering period) returns the same
  generation and `stream_reused: true`. Other successful tunes return false.
  An unhealthy stream can be restarted; this is state-based
  retry safety, **not** an exactly-once request-ID protocol.
* Without a lock, serialized competing tune requests can supersede one another.
  A tune response is a snapshot of its own lane at completion, not a promise
  that its generation will still be current when the response arrives.
* HTTP 400 means invalid input, 403 `not_lock_owner` means release used the
  wrong token, 404 unknown selection, 409 busy, and 500/503
  tuning/unavailability failures. Inspect the body; use bounded backoff for
  transient failures, not repeated immediate retunes.
* If lock acquisition's response is lost, an identical request without its
  returned token does not prove ownership. Wait for expiry or operator help;
  owner names are labels, not credentials.
* Releasing an absent lock is harmless. Renewing/releasing someone else's
  active lock requires the correct token. Recovery of the selected channel
  continues while locked; the lock prevents competing changes, not recovery.

## The Roku lane

The `roku` lane is the source Roku (10.0.0.240) through a Hauppauge HD PVR.
Its stream is the HD PVR's own H.264 (CBR 6.5 Mbit/s, 1280×720 at 60 fps,
a keyframe every 0.53 s) and AAC, copied to `stream/roku.m3u8` in 0.5 s
segments: no transcode, no `quality`. The capture runs all the time, so the
stream is usually `ready`, whatever the Roku shows, menus included. The
Roku has its own lock (`lane: "roku"`), independent of the tuners, and is
not a video lane for the legacy `/stream/live.m3u8` alias.

What the Roku shows is the lane's `selection`; `lanes.roku.roku` adds
`operation` (the last navigation), `player` (ECP's active app and player,
refreshed in the background), `generation` and `reuse_max_age_seconds`.

* **Sources** (`GET api/v1/sources/<id>`, games with `?date=YYYY-MM-DD`):
  `youtube-tv` (channels in Live-guide order, with aliases), `mlb` (the
  day's games and the route each would take: a national YouTube TV channel
  or MLB.TV), `thursday-night-football` (Prime Video), `sunday-ticket`
  (Sunday-afternoon CBS/FOX games), `nhl` (NHL games on ESPN Unlimited,
  found on YouTube TV's ESPN page; each item's `espn_unlimited` says whether
  it is an exclusive and which markets may black it out), `nwsl` (the same,
  for NWSL games ESPN lists on ESPN+), and `roku-manual`.
  Every item has an
  `id` (the `channel_id` to tune) and a `name`; games carry `game`,
  `state`, `start_time` and `playable`.
  `GET api/v1/sources` also has `listed`: catalogs in the same shape, with
  `tunable: false`, that nothing can tune (none at present; `nhl` was one
  until the ESPN page could be browsed). They are not under `sources`, so a
  client that tunes what it lists never offers them; a tune of one is
  **400**. A day's games are numbered across the whole games block, so a
  game's `tv_number` is the same in every catalog, the lineup and the guide.
* **Tune**: POST `api/v1/tune` `{"source": "youtube-tv", "channel_id": "ESPN",
  "token": …}` (games add `"date"`). **200** with `reused: true` when the Roku
  already shows that verified selection, recently and on the current capture,
  or after the still-playing check below passes (`resumed: true`). Otherwise
  **202** and an `operation`: the Roku navigates (YouTube TV takes 40–125 s,
  Sunday Ticket up to about 4 min). Poll `lanes.roku.roku.operation` until its
  `state` is `succeeded`, `failed` or `cancelled`. Options: `feed: "home"`
  or `"away"` is which of an ESPN Unlimited game's two streams to look for
  (home by default; the other if that one is blacked out; what already plays
  is not moved for it); `force: true`
  always navigates; `navigate: false` never does, answering **409**
  `not_prepared` instead; `resume: false` skips the still-playing check.
  A Sunday Ticket game plays from wherever it is watchable: when a local
  station's guide row names both teams (Sunday Ticket blacks those games
  out), or after YouTube TV shows its blackout card ("airing on your local
  station"), the Roku plays the local station instead. The selection stays
  the requested game, with `resolved_source` `{"provider": "youtube_tv",
  "label": "FOX (local station)"}`. Only when no station showing it is found
  does the operation fail with `sunday_ticket_blackout`; for the next 30
  minutes a tune of it then answers **409** `sunday_ticket_blackout` at once,
  unless `force: true`.
* **Generation**: `stream.generation` is `<capture id>.<serial>`. It changes
  when a navigation starts, when the remote moves the Roku, and when the
  capture restarts. A holder of the roku lane must fail closed when it
  changes, then tune again: an unchanged Roku comes back `reused` without
  navigating.
* **Selection**: `source_id`, `channel_id`, `date` (games), `name`,
  `verified_at`, `age_seconds`, `reusable`, `app` (the app it was verified
  in), `resolved_source` (`provider` and `label`), or `{"manual": true}` for
  Manual Roku. Null means the Roku shows something unverified.
* **Still playing**: POST `api/v1/roku/check` asks whether the verified
  selection still plays: the same app, its player playing, and a moving
  picture within 4 s. A pass renews the verification on the current capture.
  It never presses a key and needs no lock.
* **Keep-awake**: POST `api/v1/roku/nudge` `{"key", "token"}` presses one key
  on the verified selection, which **stays verified**: no Manual Roku, no new
  generation, so a lease on the picture holds. `Down` only while its player
  plays (YouTube TV's info overlay, gone in seconds), `Select` only while it
  is paused (answers "Are you still watching?"); anything else, another app,
  or no verified selection answers 200 with `"pressed": false` and a
  `reason`. Otherwise `{"pressed": true, "player": <state 1.5 s after>}`.
  VizelVision's on-air watch uses it: YouTube TV asks after about four hours
  without a key and, unanswered, quits to the home screen. The roku lane's
  status (`lanes.roku.roku`) carries `last_key_at` (wall time) and
  `key_age_seconds`: the last key TV Thing sent, else the last navigation
  (a control restart forgets the keys themselves).
* **Remote**: POST `api/v1/roku/keypress` `{"key"}` (`Home`, `Back`, `Up`,
  `Down`, `Left`, `Right`, `Select`, `Play`, `Rev`, `Fwd`, `InstantReplay`,
  `Info`, `Search`, `Backspace`, `Enter`), `api/v1/roku/text` `{"text"}`
  (up to 64 characters), and `api/v1/roku/launch` `{"app_id"}` (from GET
  `api/v1/roku/apps`). Any of them makes the selection Manual Roku. They
  answer **409** while a navigation runs; stop it first with POST
  `api/v1/roku/cancel`.
* Every change (tune, remote, cancel, `api/v1/roku/calibrate`) honours the
  roku lock exactly like a tuner change: **423** with the public lock, and an
  `override` only from a person.
* GET `api/v1/roku` is the engineering view: capture, signal and the 720p60
  calibration target, verifier, ECP. GET `api/v1/roku/preview` is an MJPEG
  stream of what the verifier sees; it keeps the decoder running.

Example: hold the Roku for a take, as vizelVision does.

```json
POST api/v1/tuner/lock  {"lane":"roku","owner":"VizelVision master","duration_seconds":90}
POST api/v1/tune        {"source":"youtube-tv","channel_id":"NBC","token":"<token>"}
GET  api/v1/status      -> lanes.roku.roku.operation.state == "succeeded",
                           lanes.roku.selection.channel_id == "NBC",
                           lanes.roku.stream.ready, lanes.roku.stream.generation
```

## Operator override and trust boundary

This API is currently for trusted LAN callers and has no authentication.
Existing `override: true` behavior is retained for the browser's explicit
operator confirmation. An explicit tune/scan/stop override revokes the
previous lease and logs the previous owner; overrides are not an authorization
boundary. An
integration must never automatically set override after a refusal. Do not
expose this API to untrusted callers. Authenticated operator-only overrides
need a separate authentication design before expanding that trust boundary.

The legacy `/api/stop` is a no-op. `/api/v1/stop` stops the requested lane
and enforces its lock; the always-on keeper may subsequently resume digital
playback. Integrations should release ownership instead of stopping shared
playback. Future breaking changes require
an explicit API version change.

## Programme guide

GET `api/v1/guide[?channel=KEY][&hours=N]` returns `channels`, an object
keyed by row, with events that have finished dropped (`hours` keeps those
starting in the next N hours). Three kinds of row share it:

* **Antenna channels**, keyed by antenna number (`7.1`), read off the air
  (PSIP) at the `refresh_times`. A read retunes the digital lane, so it runs
  at night. A/65 only promises twelve hours of it, so each channel continues
  from the web where its own events end: Gracenote's over-the-air grid for
  the market's ZIP code (`ota_listings.json`, read by `ota_epg.py` twice a
  day, two days ahead, no tuner; the `ota_guide` host setting). A row the web
  continued has `web_from` (where its listing takes over) and `listing`.
  `available`, `event_count`, `coverage_hours` and the other top-level
  figures describe the combined guide; `generated_at` and
  `coverage_hours_at_refresh` the broadcast read. `web` describes the web
  listing: `available`, `generated_at`, `coverage_hours`,
  `channels_with_events`, `unlisted` (numbers Gracenote does not list),
  `next_refresh`, `refreshing`, `last_error`. The VCR's guide timers, rules
  and search read the same combined guide.
* **YouTube TV's channels**, keyed `youtube-tv/NAME` (the Roku catalog's
  `channel_id`), with `kind: "roku"`, `source_id`, `channel_id` and `listing`
  (where the schedule came from, or null where none is published, as for
  Local Now). The listings are read from the web daily, two days ahead,
  without touching a tuner. `youtube_tv` describes them: `available`,
  `generated_at`, `coverage_hours`, `event_count`, `next_refresh`,
  `last_error` and `failed_channels`. A row whose source failed keeps its
  last listing with `stale: true`. Every YouTube TV row is listed, with or
  without events.
* **Live Sports**, keyed `games/NUMBER` (`kind: "games"`), one row per
  number of the lineup's games block. Each day's games of every game source
  are numbered together by start time, so a row's airings are different
  games, each with its own `source_id`, `channel_id` (the game ID), `date`,
  `episode_title` (the sport and what carries it) and `playable` (whether
  the Roku can be sent to it). An airing runs from the start to the
  projected final; finished games are left out. The `nhl` source is NHL
  games on ESPN Unlimited (out-of-market and ESPN+ exclusives), with
  `exclusive` and, for a team that may be blacked out, `blackout` (the
  markets: `["DC"]`). `sports` describes them: `available`, `games`, `by_source` and
  `errors` (a schedule that did not answer, by `source_id` and `date`). A
  request for one other row (`?channel=7.1`) reads no schedule and gives
  `sports: null`.
* **Internet streams** that publish listings (`guide` in
  `internet_streams.json`), keyed `internet/ID` (`kind: "internet"`, with
  `source_id` `internet`, `channel_id`, `name`, `note` and `stream_path`).
  Events have `start`, `duration`, `title` and sometimes `description`. The
  guide's Watch plays the relay (`#watch=internet%2FID` on the Watch page);
  there is nothing to record. On a second node, a stream on the primary's own
  loopback (Trains) has no row, and its `stream_path` is the primary's relay,
  `/stream/peer/internet/ID/index.m3u8`.
* **VizelVision**, keyed `vizelvision/NUMBER` (`kind: "vizelvision"`, with
  `source_id` `vizelvision`, `name` and `stream_path`), a row at each number
  it holds. They list what the station's own `GET /v1/playback` says will air:
  Up next and its schedule played forward, read at most every 30 seconds, for
  a week ahead. Events add `kind` (`game`, `block`, `show`, `backup`, `manual`,
  `recording`, `ident` or `off_air`, titled `OFF AIR`), `episode_title` (where
  it comes from), and on a game `live` and, while its final is a guess,
  `estimated`. The programme on air starts when it went on, from
  `GET /v1/queue`. `vizelvision` describes them: `available`, `paused`,
  `pause_reason` (Up next is paused, so nothing changes on the air until it
  resumes), `generated_at` and `last_error`. When the station does not answer,
  its last listing stands in for 15 minutes; after that it has no row. The
  guide's Watch plays the relay (`#watch=vizelvision%2F0` on the Watch page);
  there is nothing to record.

Every row has `key` and `kind` (`digital`, `roku`, `games`, `internet` or `vizelvision`)
and the channel-number fields above. Antenna events have `start`, `duration`, `title`, `captions`
and sometimes `description`. YouTube TV events may also have `episode_title`,
`season`, `episode`, `new`, `live` and `rating`. GET `api/v1/guide/now` gives
`now` and `next` per row under the same keys (Live Sports is not in it;
internet streams with listings and VizelVision are).
Tune a YouTube TV row through its Roku source (`source: "youtube-tv"`,
`channel_id`), and a game by its airing's `source_id`, `channel_id` and
`date`, never by a row's key.

## Recording

The VCR records the digital lane and the Roku lane into the DLNA media
library. A running recording holds that lane's lock as owner `VCR`; clients
should treat it like any other lock and not override it without asking the
person. Each lane records one thing at a time, and the two lanes record side
by side.

* GET `api/v1/recordings`: `inputs`, `active` (or null), `active_recordings`
  (every lane's), `timers` (scheduled and
  recording), `history`, `rules`, `library` (finished files), `storage`
  (`ready`, `free_bytes`, and `problems[]` each with a `fix`).
  `inputs` lists the lanes that can record, in menu order, each with `lane`,
  `name`, `available`, `modes` (the POST modes it takes), `held_by` (the
  lock owner other than the VCR, or null), `shares_with_holder` (whether a
  timer tapes alongside a holder already showing its target instead of
  waiting), `lead_seconds` (how long a timer can take to reach its target
  before the tape starts), and `sources`: catalogs under `api/v1/sources`,
  each with `id`, `name`, `items_path`, `dated` (listed per `?date=`), and
  `typical_seconds` (a game's usual length, or null). The VCR page builds
  its SOURCE menu from this list.
  A library file named `<tape> (no ads).mp4` is an ad-free copy made by the
  ad stripper, which runs outside TV Thing. Such a file carries `ad_strip`:
  `source` (the original's name), `recorded_seconds`, `kept_seconds` and
  `breaks` (the mid-show breaks it cut). `ad_strip` is null if the stripper's
  report is missing.
* POST `api/v1/recordings` with one of:
  * `{"mode": "manual", "channel_id", "start", "end", "title"?}` (Unix times)
  * `{"mode": "guide", "channel_number", "event_start"}`, padded 1 min before
    and 2 min after
  * `{"mode": "otr"}`: the digital channel now playing, to programme end

  Any mode also takes `"from_live": true`. The timer then copies the live
  lane's own HLS (the same H.264/AAC as `stream/digital.m3u8`, at the lane's quality, with no
  tap and no second encode) instead of encoding the broadcast at recording
  quality. That costs a few percent of a core instead of about one and a
  half. It is meant for tapes made for analysis. A live-encoder restart
  splits the tape into pieces, which are joined when it ends.
  
  Roku timers add `"lane": "roku"`:
  * `{"lane": "roku", "mode": "manual", "target": {"source_id", "channel_id",
    "date"?}, "start", "end", "title"?}`: a YouTube TV channel, a game, or
    `roku-manual` (whatever is on) at a time.
  * `{"lane": "roku", "mode": "otr", "end"?}`: what the Roku shows now, for
    half an hour unless `end` says otherwise.
  * `{"lane": "roku", "mode": "guide", "target": {"source_id": "youtube-tv",
    "channel_id"}, "event_start"}`: a YouTube TV airing from the guide,
    padded like a digital guide timer. It starts `lead_seconds` earlier still,
    so the Roku has reached the channel when the programme starts. The VCR
    page's GUIDE NAME search covers the antenna only, so the Roku input's
    `modes` do not list `guide`.

  The `target` fields may also be given flat, beside `lane`. The VCR page
  sends every manual timer as `{"lane", "mode": "manual", "source_id",
  "channel_id", "date"?, "start", "end", "title"?}`, using an item from one
  of that input's `sources`; the digital lane reads `channel_id` alone. Any
  other `lane` is **400** `invalid_lane`.

  A Roku timer takes the roku lock as `VCR` and navigates when it starts.
  If someone else holds the Roku on that very target, it tapes without the
  lock and stops if the holder moves away. Otherwise it waits and retries.
  It copies `stream/roku.m3u8` from near the live edge once the target is
  verified on screen: H.264 and AAC, about 2.9 GB an hour, never transcoded.

  201 returns `timer`. An overlapping timer on the same lane is **409**
  `conflict` carrying the clashing timer. There is one digital tuner and one
  source Roku, so any overlap on a lane conflicts.
* GET `api/v1/recordings/search?q=`: upcoming guide airings whose title
  contains `q`, each with `scheduled` and `conflict`.
* POST `api/v1/recordings/cancel` `{"id"}`: clears a timer, or stops the
  active recording and keeps what was taped.
* POST `api/v1/recordings/rules` `{"title", "channel_number"?}` records every
  airing of that title. POST `api/v1/recordings/rules/delete` `{"id"}`.
* GET `api/v1/recordings/file?name=` streams one library file to play in a
  browser; byte ranges are honoured for seeking. Add `&download=1` to save
  it instead (`Content-Disposition: attachment`). On a second node, files
  already archived on the primary are proxied from there (pass `&local=1` to
  read this node's local staging folder only).
* POST `api/v1/recordings/erase` `{"name"}` deletes one library file (on a
  second node, also forwards to the primary unless `"local_only": true`).
* GET/POST `api/v1/recordings/upload`: resumable, SHA-256-verified chunked
  upload used by a second node (with `primary_host` set) to archive each
  finished recording into the primary's library folder before removing its
  local staging copy. POST `api/v1/recordings/upload/abort` `{"name"}`
  discards a partial upload. Pass `?local=1` to GET `api/v1/recordings` to
  read only this node's local folder.

`api/v1/status` carries `recording`: the active timer (digital first), or
null.


### VizelVision station playback

`GET /stream/vizelvision/index.m3u8` relays the existing VizelVision master HLS.
Its relative child playlists and media resolve under `/stream/vizelvision/`.
This is a watch-only station feed, independent of the hardware lane selection;
it does not use `/api/v1/tune` and never acquires or overrides a tuner lock.
Upstream errors propagate as HTTP errors (unreachable: 502). The optional
`TV_THING_VIZELVISION_MEDIA_URL` sets the upstream HLS directory; by default it
is `http://127.0.0.1:6970/v1/master/media/`. Only flat HLS asset filenames are
accepted; query strings and Range headers are forwarded.
