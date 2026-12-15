---
schema_version: sdi.service-description/v1
service_id: fake-burger-artifact
title: Service with one artifact for the Burger and one for any target

provenance:
  basis: placeholder
  note: >-
    Test-only hypothetical description. Its burger artifact lists only the turtlebot3-burger target; its any-target artifact lists none.

devices: []
depends_on: []

artifacts:
  burger:
    architectures: [amd64, arm64]
    targets: [turtlebot3-burger]
    route:
      kind: source
      repository: https://example.invalid/sdi-test-fakes
      revision: test-only
  any-target:
    architectures: [amd64, arm64]
    route:
      kind: source
      repository: https://example.invalid/sdi-test-fakes
      revision: test-only

subscribes:
  /scan: {type: sensor_msgs/msg/LaserScan, reliability: best_effort, durability: volatile}
---

## Purpose

Test-only hypothetical service. It is not evidence that any real service exists.
