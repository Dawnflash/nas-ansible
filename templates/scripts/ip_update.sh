#!/bin/bash

# Updates public IP wherever necessary if it changes

CF_ZONE={{ cloudflare.zone }}
CF_TOKEN={{ cloudflare.token }}
HOSTNAME={{ hostname }}

INTF={{ network.uplink }}
IP6_SFX="{{ network.ipv6_suffix }}"

tg_notify () {
  echo Sending TG notification
  MSG="<b>[NAS Networking]</b> IP changed: $OLD_ADDR -&gt; $NEW_ADDR"
  telegram-send -m HTML "$MSG"
}

cf_request() {
  curl -X $1 -s "https://api.cloudflare.com/client/v4/$2" \
    -H "Content-Type:application/json" \
    -H "Authorization: Bearer $CF_TOKEN" \
    -d ${3:-"{}"}
}

check_ipv6() {
  # The SLAAC token keeps <prefix>$IP6_SFX on $INTF. Old and new prefix can coexist
  # for a while after a change, so take the longest preferred lifetime.
  NEW_ADDR=$(ip -j -6 addr show dev $INTF scope global -deprecated -tentative \
    | jq -r --arg sfx "$IP6_SFX" '[.[].addr_info[]? | select(.local // "" | endswith($sfx))] | max_by(.preferred_life_time) | .local // empty')
  if [ -z "$NEW_ADDR" ]; then
    echo "No *$IP6_SFX address on $INTF"
    return
  fi

  ZID=$(cf_request GET "zones?name=$CF_ZONE" | jq -r '.result[0].id')
  CHANGE=0
  while read RID ADDR; do
    CHANGE=1
    OLD_ADDR=$ADDR
    cf_request PATCH "zones/$ZID/dns_records/$RID" "{\"content\":\"$NEW_ADDR\"}" | jq -r '.result.name + ": " + (.success | tostring)'
  done < <(cf_request GET "zones/$ZID/dns_records?type=AAAA&per_page=100" \
    | jq -r --arg sfx "$IP6_SFX" --arg new "$NEW_ADDR" '.result[] | select((.content | endswith($sfx)) and .content != $new) | .id + " " + .content')
  [ $CHANGE -eq 1 ] && tg_notify
}

check_ipv4() {
  NEW_ADDR=$(dig +short txt ch whoami.cloudflare @1.1.1.1 | tr -d \")
  ZID=$(cf_request GET "zones?name=$CF_ZONE" | jq -r '.result[0].id')
  CHANGE=0
  cf_request GET "zones/$ZID/dns_records?type=A" | jq -r --arg host $HOSTNAME '.result[] | select(.name | endswith($host)) | .id' > /tmp/rids
  while read RID; do
    OLD_ADDR=$(cf_request GET "zones/$ZID/dns_records/$RID" | jq -r .result.content)
    [ $OLD_ADDR = $NEW_ADDR ] && continue
    CHANGE=1
    cf_request PATCH "zones/$ZID/dns_records/$RID" "{\"content\":\"$NEW_ADDR\"}" | jq -r '.result.name + ": " + (.success | tostring)'
  done < /tmp/rids
  [ $CHANGE -eq 1 ] && tg_notify
}

while true; do
  check_ipv6
  check_ipv4

  sleep 300
done
