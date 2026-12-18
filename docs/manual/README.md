# FoamMesh user manual (built)

This folder holds the FoamMesh user manual as a static HTML site: `index.html`,
`page/`, `tab/`, `options.html`, `assets/` and `media/`. In the application,
**Help > User manual** opens `index.html` in your default web browser. It works
from the disk with no server and no network, search included.

The site is generated from the manual's sources and copied here by the release
process. Do not edit the files by hand: the next release replaces everything in
this folder except this README.

The installer ships this folder inside the program (next to `LICENSE`), so the
manual a person reads matches the version they run. When the folder holds no
`index.html` (a source checkout before a release), Help > User manual opens
`docs/user_manual/getting_started.md` instead.
