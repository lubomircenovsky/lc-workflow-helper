# LC Workflow Helper 0.6.1

This release improves Auto mode in CAD Mesh Reconstruction. Many parts that used to fail because of open or intersecting geometry now give a usable result, hole sizes and sheet thickness are protected, and cleanup after a run has its own section in the panel.

## CAD Mesh Reconstruction

### Post-Run Cleanup

- **New Post-Run Cleanup section** between Run Settings and Results, in both Auto and Power user.
- **Finish Selected Meshes** applies up to three steps to the selected meshes: Clear Normals, Limited Dissolve (0.1° by default) and Sharp by Angle (60° by default). Each step can be turned off.
- Use it when large flat faces of a result show uneven shading.

### More parts completed in Auto

- **Open parts** stay open and are simplified inside an unchanged boundary. This needs the Lightweight objective and Curve Reduction above 0.
- **Repair Self-Intersections** (on by default) tries an exact self-union on a working copy. The copy is used only if the outer shape and topology stay within strict limits.
- **Allow Fused Overlaps** (off by default) also accepts a union that joins overlapping walls.
- With Lightweight, a part that cannot be repaired is delivered with its defects kept and reported, instead of failing the whole object.
- **Retry with Open Repair** repeats a run for a single open part when it can be closed cleanly.
- Open and repaired parts are always marked REVIEW, never PASS.

### Dimensions and shape

- **Preserve Hole Dimensions** limits the loss of clear diameter to 1% for detected circular holes.
- **Preserve Sheet Thickness** coordinates matching inner and outer bends and checks thickness within 5%.
- **Scale Detection to Solid** fits features relative to the size of each solid.
- Large arcs follow the outline more closely, and rounded edges no longer get a visible step next to a dense row.
- All three options are on by default. They can keep more segments than Curve Reduction asks for.

### Support loops

- A positive **Perimeter Clearance** is shortened only on the sides that are blocked. The rest of the loop keeps the full distance.
- **Editable** now prefers a result with support loops even when one region could not be rebuilt.
- **Lightweight** with clearance 0 skips the support loop variant when the simpler result is already lighter.

### Quality check and speed

- **Quality check** in the result details compares outline, area, volume, holes, wall thickness and new intersections with the source.
- **Highlight Issues** marks the affected places in the viewport without changing the mesh.
- Identical single-solid parts are reconstructed once per batch and reused.
- Small solids share workers, and trial validation is faster with the same limits.

## Test results

Auto with Lightweight and Curve Reduction 80, on 546 objects from three part libraries:

| | Start of this work round (24 Dec) | 0.6.1 |
|---|---|---|
| Objects with every solid delivered | 370 | 540 |

- Of the 540 objects, 217 are PASS and 323 are REVIEW. Triangles across the set fell by 15.1%, and no new intersections were found.
- "Delivered" does not always mean simplified or closed: 102 objects have open surfaces and 68 keep defects from the source.

## Known limits

- Solids with zero-area triangles in the source still fail. This is the reason for the 6 incomplete objects above. Repair the source first.
- The open part and defect handling needs Lightweight. With Editable, such parts still fail unless a repair succeeds.
- Wall thickness and outline values in the quality check are sampled approximations. The wall value can report a loss that is not real.

## Validation

- All 308 unit tests and 54 native Blender 5.2.3 tests pass. Seven native tests that need external data were skipped.
- The extension ZIP was built and validated with the official Blender 5.2 `extension build/validate`, and an isolated install was tested.
