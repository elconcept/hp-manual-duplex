# hp-manual-duplex
Source recovered from the former NAS build directory. This context contains
only application source and its Dockerfile. Runtime credentials, input files,
output data and service state stay outside the image.

Prepared tag: `concept5400/hp-manual-duplex:latest`.
This application is not started by the build workflow.

## Archive
Archived application; no NAS deployment. Source recovered from the original build context at revision 4ff827169aae9b3959db16c3a55b4f69736042b2. Instance-specific addresses and hostnames have been replaced with non-routable documentation placeholders. Configure runtime credentials via environment variables. Printing remains disabled by default.

For image publication, create the public Docker Hub repository concept5400/hp-manual-duplex and set the repository Actions secret DOCKERHUB_TOKEN. Without this secret the workflow builds locally in CI only.
