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
- `nav2-navigation` uses the `jazzy-debs-burger` artifact, which runs Nav2 with
  the TurtleBot3 Burger parameters (`burger.yaml`). Its digest differs from
  C-05's.
- `nav2-localization` uses the same `jazzy-debs` artifact as C-05, so its
  digest equals C-05's. Its `waffle_pi.yaml` has the same AMCL and map-server
  values as `burger.yaml`.

## Source

- Commit: `28db5f5efad9855cce9fb37bca31cf8770e2d0a6`.
- Image-build execution ID: `7054599c-69ab-4b04-9ce2-189e78e69c0c`. The images
  carry the tags `jazzy-debs-7054599c-69ab-4b04-9ce2-189e78e69c0c`
  (`nav2-localization`) and
  `jazzy-debs-burger-7054599c-69ab-4b04-9ce2-189e78e69c0c` (`nav2-navigation`).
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
