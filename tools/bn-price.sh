#!/bin/bash
# bn-price.sh — Binance price lookup from regions where api.binance.com
# returns HTTP 451.
# Spot: data-api.binance.vision (public market-data mirror, no geo block).
# Futures: fapi.binance.com, resolving via 8.8.8.8 and connecting with
# --resolve so a poisoned/blocking local DNS cannot redirect the request.
# Usage: bn-price.sh SYMBOL [spot|futures|both]   e.g. bn-price.sh BTCUSDT both
set -u
SYM="${1:-BTCUSDT}"
MODE="${2:-both}"

if [ "$MODE" = "spot" ] || [ "$MODE" = "both" ]; then
  echo "--- spot $SYM (vision) ---"
  curl -s --max-time 15 "https://data-api.binance.vision/api/v3/ticker/price?symbol=$SYM" \
    || echo "spot query failed"
  echo
fi

if [ "$MODE" = "futures" ] || [ "$MODE" = "both" ]; then
  echo "--- futures $SYM (fapi) ---"
  IP=$(dig +short @8.8.8.8 fapi.binance.com | grep -E '^[0-9.]+$' | head -1)
  if [ -n "$IP" ]; then
    curl -sS --max-time 30 --resolve "fapi.binance.com:443:$IP" \
      "https://fapi.binance.com/fapi/v1/ticker/price?symbol=$SYM"
    echo
    curl -sS --max-time 30 --resolve "fapi.binance.com:443:$IP" \
      "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=$SYM"
    echo
  else
    echo "futures query failed (DNS resolution failed)"
  fi
fi
