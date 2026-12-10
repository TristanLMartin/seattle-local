#!/usr/bin/env bash
# Add an M3U tuner and its XMLTV guide to Jellyfin Live TV, then start "Refresh Guide".
# Same result as Dashboard -> Live TV -> Tuner Devices / TV Guide Data Providers by hand.
#
#   JELLYFIN_API_KEY=... ./add-to-jellyfin.sh
#
# Env (defaults in brackets):
#   JELLYFIN_URL      Jellyfin as seen from where you run this script  [http://localhost:8096]
#   JELLYFIN_API_KEY  Dashboard -> API Keys -> +                       (required)
#   TUNER_NAME        name shown in Jellyfin                            [Local News]
#   TUNER_URL         M3U URL or path as seen *by Jellyfin*            [http://seattle-local:8080/playlist.m3u]
#   GUIDE_URL         XMLTV URL or path as seen *by Jellyfin*          [http://seattle-local:8080/epg.xml]
#   TUNER_COUNT       simultaneous streams (must be > 0)               [4]
set -euo pipefail
J=${JELLYFIN_URL:-http://localhost:8096}; J=${J%/}
: "${JELLYFIN_API_KEY:?set JELLYFIN_API_KEY (Jellyfin Dashboard -> API Keys)}"
NAME=${TUNER_NAME:-Local News}
TUNER=${TUNER_URL:-http://seattle-local:8080/playlist.m3u}
GUIDE=${GUIDE_URL:-http://seattle-local:8080/epg.xml}
COUNT=${TUNER_COUNT:-4}
H=(-H "X-Emby-Token: $JELLYFIN_API_KEY" -H "Content-Type: application/json")
curl -sf "${H[@]}" "$J/System/Info" >/dev/null || { echo "can't reach Jellyfin at $J, or the API key is wrong" >&2; exit 1; }
json() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1"; }

if curl -sf "${H[@]}" "$J/System/Configuration/livetv" | grep -qF "\"Url\":$(json "$TUNER")"; then
  echo "tuner for $TUNER already exists"; exit 0
fi
TID=$(curl -sf "${H[@]}" -X POST "$J/LiveTv/TunerHosts" -d "{\"Url\":$(json "$TUNER"),\"Type\":\"m3u\",
  \"FriendlyName\":$(json "$NAME"),\"ImportFavoritesOnly\":false,\"AllowHWTranscoding\":true,
  \"AllowFmp4TranscodingContainer\":false,\"AllowStreamSharing\":true,\"FallbackMaxStreamingBitrate\":30000000,
  \"EnableStreamLooping\":false,\"TunerCount\":$COUNT,\"IgnoreDts\":true,\"ReadAtNativeFramerate\":false}" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["Id"])')
echo "tuner added: $TID"
PROV=$(curl -sf "${H[@]}" -X POST "$J/LiveTv/ListingProviders?validateListings=false&validateLogin=false" \
  -d "{\"Type\":\"xmltv\",\"Path\":$(json "$GUIDE"),\"EnabledTuners\":[\"$TID\"],\"EnableAllTuners\":false,
  \"NewsCategories\":[],\"SportsCategories\":[],\"KidsCategories\":[],\"MovieCategories\":[],\"ChannelMappings\":[]}" |
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("Id", "?"))')
echo "guide added (this tuner only), provider id: $PROV"
TASK=$(curl -sf "${H[@]}" "$J/ScheduledTasks?isHidden=false" |
  python3 -c 'import json,sys; print(next(t["Id"] for t in json.load(sys.stdin) if t.get("Key") == "RefreshGuide"))')
curl -sf "${H[@]}" -X POST "$J/ScheduledTasks/Running/$TASK" && echo "guide refresh started"
