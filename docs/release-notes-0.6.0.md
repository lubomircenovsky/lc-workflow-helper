# LC Workflow Helper 0.6.0

This release is mostly about CAD Mesh Reconstruction. It reconstructs far more holes, bends and cutouts, gives cleaner faces for manual editing, and helps you find and fix the source geometry that blocks a run. It also adds an Annotations panel and removes Babylon Bake & Export.

## CAD Mesh Reconstruction

### More features reconstructed

- **Shared bends.** Bends that meet each other or share a rim (mitred corners, adjacent sheet bends) can now be reconstructed together. Previously the whole set was dropped when one of them failed.
  - A rim vertex that two bends would move differently stays at its original position.
  - Bends that fail as a group are split and retried, within the existing attempt limit.
- **Cutouts.**
  - Rectangular cuts keep their original straight walls.
  - Slots get a support frame aligned with their long edges.
  - Non-circular openings can use an offset contour.
- **Faster, broader search.** When there are more features than attempts, screening tests them in batches and splits the failed batches. A few bad features no longer leave the rest untried.
- **Planar faces with notches.** A flat face whose straight edge is interrupted by notches could produce a nanometre-thin triangle. That made every feature on the face fail. This is fixed, and results that already worked stay exactly the same.
- **Split CAD seams.** Seams split at identical coordinates are rejoined before solids are separated, but only when the result is a clean closed mesh.
- **Revolved Profiles** (opt-in, Run Settings) reduces standalone turned parts with regular rings, such as cones and spheres.
- On the internal test set of 27 sheet-metal solids, the triangle count fell from about 56,400 to 49,100, and 814 features are reconstructed.

### Auto mode

- **Curve Reduction** replaces the separate deviation fields.
  - 0 keeps the original curve samples.
  - The default 80 targets 12 sides around a circle.
  - 100 targets 8 sides around a circle and 2 along a quarter turn.
- **Perimeter Clearance** controls support spacing. Zero picks it automatically.
- **Search** choices, under Run Settings:
  - **Thorough** is the default.
  - **Fast** stops early when the preferred variant fully passes.
- **Hide Overlapping Inputs and Results** is on by default. After a complete run, it hides each source and older results only when every solid has a validated output.

### Cleaner output for manual editing

- **N-gons.** Flat regions that reconstruction did not touch are merged into n-gons, even on solids with rebuilt bends. A region stays triangulated when it has more than one material, carries a protected role, or borders a support ring.
- **Smooth shading.** Normals are continuous across the seams of shared bend strips. This removes the visible shading lines.
- **Sliver reporting.** Thin triangles copied unchanged from the source no longer trigger REVIEW. The report counts them separately as inherited.

### Finding and fixing problem geometry

- **Select Problem Areas** now works for Auto results too. It selects the intersecting faces or the open edges that blocked a solid.
- **Vertex Group.** The new button next to it assigns the same geometry to a vertex group on the source: `CAD_Problem_Intersections` or `CAD_Problem_OpenEdges`.
- **After a batch,** a dialog lists the blocked sources and offers to mark them all at once.
- The mesh itself is never changed. Vertex groups do not affect Retry.
- **Repair Open Solids** (opt-in, Run Settings) closes unwelded CAD seams up to 0.2 mm and caps flat open loops. It applies only to solids whose topology blocks reconstruction.

### STEP import (optional)

- **Input → Import STEP Solids** reads closed .step / .stp solids through an external Python with `cadquery-ocp-novtk`.
- Set **STEP Python** in the extension preferences.
- Existing Blender meshes do not need it.

## Annotations

- **New Annotations panel**, placed under Scene Info. It includes layers, opacity, thickness and onion skinning.
- Files with a saved panel order get the new category in its default place. Your other categories keep their order.

## Removed

- **Babylon Bake & Export** has been removed, together with its panel, settings and tests.

## Validation

- All 161 unit tests pass.
- Native Blender 5.2.3 tests for CAD reconstruction and panels pass. Tests that need external inputs are skipped.
- CAD results were compared against the previous engine on fixed test sets: 14 production models and 27 sheet-metal solids. Validation gates were not relaxed.
- The extension ZIP was built and validated with the official Blender 5.2 `extension build/validate`, and an isolated install was tested.
