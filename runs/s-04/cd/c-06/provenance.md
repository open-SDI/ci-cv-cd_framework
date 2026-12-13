# C-06 Frozen CD Inputs

These files are the inputs of a C-06 CD run on its own. The CD Stage reads them
in place of the Composition and Image-build Stages it would otherwise wait for,
so every run deploys the same images:

```sh
deployment/jenkins/bin/stack --config /tmp/sdi-jenkins-verify/controller.env --project-name sdi-jenkins-verify run-stage cd --run-request runs/s-04/s-04-tc-03-c-06-fixture.yaml --frozen-inputs runs/s-04/cd/c-06
```

- `composition-blueprint.json` and `deployment-schema.json` are hand-written.
  They place `nav2-localization` on `burger` and `nav2-navigation` on `orin`.
- `image-build-result.json` is the unchanged output of one real Image-build
  run, with `evidence_basis` `implemented`. It names each image by digest.
- The images carry the `waffle_pi.yaml` parameters from TurtleBot3, the same
  as the C-05 images. The service repository has no burger parameters yet, so
  the image digests equal C-05's. Only the placement host differs.

## Source

- Commit: `1e83727e9a177f6a072e8d0adebb0d1ed108423d`.
- Image-build execution ID: `ddef375a-2224-445b-9a88-2fc2874267e7`. The images
  carry the tag `jazzy-debs-ddef375a-2224-445b-9a88-2fc2874267e7`.
- Image archive: `~/sdi-frozen-images/s-04-cd-c-06/` on the host that ran the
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
- C-06 has no `dispatch-local` Fixture chain. It runs only as a single-Stage
  CD run.
- A newly started stack, including one started after `stack destroy`, has an
  empty pipeline registry. Copy the images in before the first CD run:

```sh
deployment/jenkins/bin/frozen-images --project-name sdi-jenkins-verify seed --result runs/s-04/cd/c-06/image-build-result.json --archive ~/sdi-frozen-images/s-04-cd-c-06
```
