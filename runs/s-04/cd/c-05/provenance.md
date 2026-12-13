# C-05 Frozen CD Inputs

These files are the inputs of a C-05 CD run on its own. The CD Stage reads them
in place of the Composition and Image-build Stages it would otherwise wait for,
so every run deploys the same images:

```sh
deployment/jenkins/bin/stack --config /tmp/sdi-jenkins-verify/controller.env --project-name sdi-jenkins-verify run-stage cd --run-request runs/s-04/s-04-tc-03-c-05-fixture.yaml --frozen-inputs runs/s-04/cd/c-05
```

- `composition-blueprint.json` and `deployment-schema.json` are hand-written.
  They place `nav2-localization` on `waffle` and `nav2-navigation` on `orin`.
- `image-build-result.json` is the unchanged output of one real Image-build
  run, with `evidence_basis` `implemented`. It names each image by digest.

## Source

- Commit: `be86604daa7728d584f03974aae7a0a993ce22f7`.
- Image-build execution ID: `a34de9d8-6f0f-417f-ba02-e3dd0a25ab16`. The images
  carry the tag `jazzy-debs-a34de9d8-6f0f-417f-ba02-e3dd0a25ab16`.
- Image archive: `~/sdi-frozen-images/s-04-cd-c-05/` on the host that ran the
  build, written by `deployment/jenkins/bin/frozen-images export`. Each host
  keeps its archive at that path.

The order was fixed. The canonical Image-build run came first, then the export
to the archive, then this commit. An export that failed would have stopped the
commit.

## Rules

- Never regenerate these files. `regenerate-fixtures --pin-frozen` refuses a
  directory that holds an Image-build result.
- `integration/tests/test_frozen_cd_inputs.py` fails when the target profile
  changes. A new profile, or any other change to these inputs, needs a new
  canonical Image-build run, a new export, and a new commit of all three files.
- A newly started stack, including one started after `stack destroy`, has an
  empty pipeline registry. Copy the images in before the first CD run:

```sh
deployment/jenkins/bin/frozen-images --project-name sdi-jenkins-verify seed --result runs/s-04/cd/c-05/image-build-result.json --archive ~/sdi-frozen-images/s-04-cd-c-05
```
