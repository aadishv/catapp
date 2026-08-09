#!/usr/bin/env bash
set -euo pipefail
bucket=${CATAPP_BUCKET:?Set CATAPP_BUCKET}
prefix=${CATAPP_PHOTO_PREFIX:-photos}
aws s3 ls "s3://$bucket/$prefix/" --recursive | awk '
 $4 ~ /\/320.webp$/  { n320++;  s320 += $3 }
 $4 ~ /\/768.webp$/  { n768++;  s768 += $3 }
 $4 ~ /\/1600.webp$/ { n1600++; s1600 += $3 }
 END {
   printf "variant objects bytes gibibytes\n"
   printf "320  %d %.0f %.3f\n", n320, s320, s320/1073741824
   printf "768  %d %.0f %.3f\n", n768, s768, s768/1073741824
   printf "1600 %d %.0f %.3f\n", n1600, s1600, s1600/1073741824
 }'
