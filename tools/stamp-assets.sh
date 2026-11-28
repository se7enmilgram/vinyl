#!/bin/sh
# pre-commit: stamp docs/index.html with a hash of the STAGED docs/app.js (app.js?v=<hash>), so a browser
# never pairs a fresh index.html with a stale cached app.js (GitHub Pages: max-age=600).
# Install: ln -sf ../../tools/stamp-assets.sh .git/hooks/pre-commit
cd "$(git rev-parse --show-toplevel)" || exit 0
git cat-file -e :docs/app.js 2>/dev/null || exit 0
h=$(git show :docs/app.js | sha1sum | cut -c1-10)
grep -q "src=\"app.js?v=$h\"" docs/index.html && exit 0
sed -i -E "s#src=\"app\.js(\?v=[0-9a-f]*)?\"#src=\"app.js?v=$h\"#" docs/index.html
git add docs/index.html
