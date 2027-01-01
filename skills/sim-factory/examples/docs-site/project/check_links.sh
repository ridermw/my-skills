#!/bin/sh
# Fail if a Markdown link names a file that does not exist.
status=0
for page in pages/*.md; do
  for link in $(grep -oE '\]\([^):#]*\.md(#[^)]*)?\)' "$page" | sed 's/^](//; s/)$//; s/#.*$//'); do
    if [ ! -f "pages/$link" ]; then echo "$page: missing $link"; status=1; fi
  done
done
exit $status
