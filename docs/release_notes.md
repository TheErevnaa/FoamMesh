# FoamMesh Release Notes

## 1.1.22 — 2026-12-31

A correction release. A deep audit of 1.1.21 and a check of every viewport tool
found 107 faults in the program and more in the view; they are repaired here,
each with a test of its own, together with the older open ones.

**What changes in how you work**

- **The box round an outside flow has six sides now.** On snappyHexMesh the
  sides of a padded box are `far_field_xMin` to `far_field_zMax`, as they
  already could be set one by one. *One patch* in *Outer domain...* brings the
  single `far_field` back.
- **Limits of levels take a length.** Type `2 mm` in place of a level; the
  nearest level is taken and the size line says the cell.
- **Several boundaries are renamed at once**: by prefix and number, by find and
  replace, or by the side of the body they lie on.
- **The edges of a 2D section are picked in the view and named before the first run.**
  Under *Edge names* on Generate mesh, *Show curves* lists them with their
  lengths. Typing curve numbers still works.
- **The ruler is now Measure** in the top bar, and measures only on the model.
- A project file with a very large surface is smaller, and an earlier FoamMesh
  cannot open such a file; it says that a newer one is needed.

**Meshes that came out wrong**

- *First and relative final* layers: a first height typed in metres came out
  several times too thick where a surface has a minimum and a maximum level.
- Automatic sizing gives thin bodies with flat sides a size of their own. They
  could be missing from the mesh. *Cells across body* sets how many.
- Gmsh: the repair of poor cells no longer makes the wall layers thicker.
- Gmsh formats of a model with a turned periodic pair were damaged on export.
- *Wrap* keeps the size of the body. It made every part larger by most of a
  grid cell on each side.
- A model far from the origin keeps its exact points.
- A solid of *Build solid* moves, turns and scales with the model.
- *Mesh > Repair* repairs the surface that is meshed, not only its picture.
- Turning or mirroring the model takes the sides of the outer domain along.
- Boundaries keep their layers, bands and sizes when they are renamed, merged
  or split.
- Gmsh, step by step: sizes on curves and at points, the Options list and the
  target size stay as they were set. *Save as my defaults* no longer changes
  other projects unseen, and a column says who set each option.
- Fans, porous jumps and inner sheets keep their area when layers are grown.
  Where one lost 3 % or more, the check says so.

**Import**

- STL files in capitals, OBJ files with more than 64 groups, and damaged files
  are read or refused in a sentence.
- A file that is in the case already is named. A flat section can be meshed in
  2D with one answer. *Load mesh* asks for the unit and shows the size.
- A `.foammesh` file that holds an SU2 mesh only says that it was saved in the
  SU2 pipeline and can be opened only in SU2Flow.

**The view**

- *Surface opacity* works in every view. *Feature edges* follow hidden and
  exploded parts. *Reset inspection* puts everything back.
- A view that needs a mesh is grey and says why.
- The card under the pointer gives the edge length of a cell and the name of a
  surface.
- In *Outer domain...* the side of the row you are in is lit in the view.

**Checking**

- *Aspect ratio* is the figure of checkMesh everywhere.
- The first layer height in the mesh stands beside the one asked, and *First
  cell height* colours the walls. *Mesh quality* also shows the size asked and the size measured for
  each control, and finds the worst cells of one boundary.
- A repaired mesh keeps the verdict of your own limits. A report written after
  a change of the mesh says that it is of another mesh.

**Runs and projects**

- A case held by another computer says which one and since when, and can be
  taken over.
- A cancelled first run keeps the steps. A crash during a restore or a run puts
  the finished mesh back.
- A full disk, a missing Linux distribution, the stage time limit and waiting
  for WSL are said in plain words.
- Bodies built in Gmsh, groups and roles count as unsaved work. The question at
  closing lists what changed. A read-only file says so in the title.
- Backspace in a number box no longer stores the first digit of the old number.

**Export**

- Under the formats a line says what each one keeps and does not keep.
- What was written in a Gmsh format is read back and compared.

**Command line and local API**

- `--read-only` and `--take-over` work, wrong values end in a sentence and exit
  code 2, and `check --quiet` gives the verdict of OpenFOAM.
- An unknown parameter is refused by name, and every operation publishes the
  parameters it takes.
- New: `case.take_over`, `geometry.rename_many`, `presentation.captures`, and
  undo and redo of the latest step. The section panel, the font and the text
  size of a picture can be set. During a run the runtime can be read.
- A server held to allowed folders no longer writes outside them.

## 1.1.21 — 2026-12-28

A small release after 1.1.20: one mesh that OpenFOAM refused, and what a
program connected over the local API sees and shows.

**Meshes**

- **Symmetry over several sides, for OpenFOAM.** A symmetry group from FoamCAD
  that covers several sides of a wind tunnel was written as one
  *symmetryPlane*, and checkMesh refused the mesh as not planar. It is written
  as *symmetry* now. One flat side stays *symmetryPlane*, and so does a type
  you chose yourself.
- **External aero beside an imported fluid volume.** The preset no longer puts
  an outer box round a part that already holds the fluid. The import says so.
  A solid by itself keeps its outer box.

**Export**

- *Open in SU2Flow* and *Open in FoamFlow* become available by themselves once
  the mesh is made and checked, also on an Export page that was open already.
  While a check still runs, the page names it.

**Show steps** (View menu)

- Every value a connected program sets is entered and held one after the
  other, also those of a list row such as a size box. When its page is closed,
  a small card says the value.
- Changes to a locked step are refused at once instead of being shown first.

**Local API**

- It listens as soon as the window exists. `GET /health` answers `ready` and
  `doing`, and other calls wait until the window is up.
- Long lists in an answer are shortened, with their count. Send `detail: true`
  for all of it. A program that reads the full lists has to send it.
- The header `X-Show-Steps-Seconds: 0` does one call without showing it. The
  setting of the person stays as it is.

## 1.1.20 — 2026-12-28

FoamMesh 1.1.19 was used the way a person uses it: nearly every setting was
changed at least once, and 359 models were meshed by themselves. This release
repairs what was found, about 400 faults, most of them small. The ones that
could give a wrong mesh come first.

**Check meshes made with 1.1.19**

- **Bodies that overlap.** On Gmsh two overlapping bodies could both be meshed
  in full and be called Good; Preparation now names them and the run is
  refused. On snappyHexMesh one of the two could get no cells without a word.
  Check: join overlapping bodies in CAD.
- **Closed spaces left out, on snappyHexMesh.** Only the spaces with a region
  point are meshed, and nothing said which were left. The run, the Regions page
  and the verdict now name each one, with a point to add. Check: every body
  and chamber you expect has cells.
- **Debug and *Write the mesh after each step*, on snappyHexMesh.** With one of
  these on, the plain base grid could be taken for the finished mesh. Check:
  the number of cells.
- **Own blocks that do not meet.** Part of the geometry could stay without a
  mesh. Blocks that do not join, and geometry outside the grid, are named.
- **Refinement boxes and cylinders, on snappyHexMesh.** A drawn shape could be
  treated as a wall, which snapped the mesh to it and grew layers on it. It
  only refines its volume now. A distance refinement is kept when a band is
  added.
- **Leave these patches out** (Layers) had no effect when another group held the
  same surface.
- **Mesh → Scale.** *Mirror* turned every cell inside out, and a factor of 0
  shrank the mesh to a point. The first is right now, the second is refused.
- **Repairs at import, on Gmsh.** *Sew faces* with *Make solids* could fill a
  closed space inside a body or lose bodies, and *Fix small edges* could leave
  a body open. Such a repair is now left out, or refused, and the window says so.
- **Split every cell about its centre, on Gmsh** was mostly lost. It is kept.
- **Fluent files.** Inlets, outlets and symmetry were written as walls or as
  another type. They follow the purpose set on Geometry now.

**What works differently**

- **Unit of a file.** STL, OBJ and other files that hold no unit are no longer
  given a guessed one. The import window suggests a unit and waits until you
  choose. On the command line, add `--unit`.
- **Automatic cell size with an outer domain, on snappyHexMesh.** The cells
  follow the body, not the box, and grow away from it. Meshes have more cells
  than before: a detailed model at Fine can reach 3 to 4 million.
- **Layers that do not fit, on Gmsh.** The run is no longer lost. The layers are
  thinned, then left out where they do not fit, and the result says where.
- **Layers in pipes, on snappyHexMesh.** The proposed *Min medial axis angle* is
  100 instead of 130, so plain pipes get their layers. In a few places, such as
  a tee, they cover a little less.
- **Far field in the file.** A surface named far field is no longer a wall and
  gets no layers.
- **A project that is open already.** FoamMesh says so, and offers to open it
  only to read or to take it over.
- **Write-protected files** are not replaced by an export.

**New**

- **Outer box, side by side.** With *Set each side*, every side has its own
  distance, name and type. A building can stand on the ground, with an inlet, an
  outlet and symmetry around it.
- **Fans and porous sheets** can be set on one face of a CAD body on
  snappyHexMesh, and on the wall between two solids on Gmsh.
- **2D meshes of a face built in FoamMesh**, on Gmsh.
- **Shapes and the grid.** A zone or refinement shape that lies wholly outside
  the background grid, or holds the whole grid, is named before the run on
  snappyHexMesh, with what comes of it.
- **Place points** (Gmsh tools) counts the points and can undo the last one.

**The window**

- **Crash repaired.** Adding a periodic pair or a refinement group could end the
  program. A periodic pair can be stored on Gmsh again.
- **Large meshes.** An export of 3 million cells from several cores takes about
  one minute instead of nine. *Show elements* no longer holds the window.
- **Cancel during Layers.** The snapped mesh that was kept is shown, and the run
  can go on from the page.
- **Tab** goes through the fields of the page first, then its buttons, then the
  other panels.
- **Preview layers** draws every wall with layers in clear orange.
- **Refusals with a reason.** Many settings that failed in the middle of a run,
  such as a split that does not match the cores, an empty background patch or a
  zone inside a zone, are refused before it, in plain words.

**Known limits**

- A CAD file and an STL file imported together on Gmsh are refused only at the
  run. Use one kind.
- *Cores* on Auto can use more cores than a small mesh gains from.
- The boundaries of a 2D section are named by curve number.
- SU2 meshes cannot be imported, and an imported mesh cannot be exported.
- Thin layers on very detailed bodies, such as propellers, can still give a mesh
  rated Poor.
- The limits of 1.1.19 below still hold.

## 1.1.19 — 2026-12-26

This release is mostly about results you can rely on. Several faults of
1.1.18 could give a wrong mesh or lose work without a word; they are named
first, the ones to check a mesh of 1.1.18 for at the top. If one of them fits
a mesh you made with an earlier version, make that mesh again.

**Check meshes made with 1.1.18**

- **Flat faces beside layers, on Gmsh.** Where boundary layers end at a flat
  face that has none (an inlet, an outlet, a symmetry face), that face could
  bend out of its plane, by several millimetres on a small half pipe. Smaller
  cells did not cure it, and the mesh check could pass. The face stays flat
  now, and a mesh in which one does not is refused. Check: look along such
  faces from the side; without layers they are right.
- **A failed check shown as Good, on Gmsh.** When the OpenFOAM mesh check
  stopped with an error, for instance on a symmetry plane that is not flat,
  the mesh was still called Good and exported. It is now called not checked
  or unusable, with the reason, also on Export. Check: run checkMesh on the
  exported case and read its last lines.
- **Refine or Delete before writing, on Gmsh.** After *Refine by splitting*,
  *Delete* or another change in the Gmsh session, writing with *Accepted run*
  as the source could write the changed mesh under the name of the run. The
  page now asks, and the file says which mesh it is. Check: compare the
  number of cells in the file with that of the run.
- **A zone on the only solid, on snappyHexMesh.** Making the only solid of a
  case porous, rotating or a cell zone could mesh the background block
  instead of the solid, without its walls. The outer walls of a solid made a
  zone stay walls now. Check: the mesh has the size of your part, and its
  walls are in the list of boundaries.
- **Named solids of an STL file that meet smoothly, on Gmsh.** Two solids that
  join without an edge, such as two halves of a curved wall, became one
  boundary: the second name was missing, and the mesh was called Good. Every
  named solid keeps its boundary now, and a mesh that lacks one is not Good.
  Check: every name of your STL file is in the list of boundaries.
- **Slim parts at the automatic size, on snappyHexMesh.** The automatic cell
  followed the size of the whole part, not its width. A long pipe could get
  cells as wide as its bore: a mesh far too coarse, partly outside the pipe.
  A newly imported slim part now gets about four cells across its width; where
  the cells are still too large, the run says so and names the size to set.
  Check: there are at least four cells across the narrowest part of the flow.
- **A comma in a number box.** 0,4 was read as 4, and 1,5 as 15. A comma is a
  decimal point now. Check: sizes and layer heights you typed with a comma.
- **Repair of edges shared by several faces.** The repair for "non-manifold"
  edges could remove parts of real walls, such as a baffle in a duct or the
  wall between two bodies, and leave the surface open. It removes small loose
  fins only. Check: look at the geometry after such a repair; if a wall is
  missing, import the file again.
- **Typed target size on Gmsh.** With the size field in use, a target size
  typed afterwards was ignored. What you typed last now counts.
- **Regenerate affected with layers, on Gmsh.** It could fail the first time,
  or leave surfaces out of the mesh. It makes the mesh of a full run now.
  Check: if you used it, run Generate again.
- **Small bodies in a 2D section, on Gmsh.** With the automatic size, an
  aerofoil in a large section got only a few edges a side. The size now comes
  from the body and grows outwards, so such a mesh has more cells. A round
  body keeps the size it had. Check: count the edges along the body, or type
  a target size.
- **A step that could not be kept.** With the disk nearly full, Snap or Layers
  on snappyHexMesh could start from the step of an earlier run, and a joined
  or refined mesh could be cut short. An older step is no longer used, and a
  mesh that is cut short is refused.
- **2D and solids in SU2 files.** A section not parallel to the XY plane was
  written with no area, one turned about another axis than x was written
  wrongly, and a solid beside a fluid became one region with it. All are
  refused now, with the reason.
- **Import of several files at once.** When one file failed, the good ones
  stayed in the case unseen and were meshed.
- **Wrapped geometry.** A wrap kept only the largest body, so a second body or
  an obstacle in the flow could be missing. Every body is kept.
- **A wrap that went inside.** With an opening wider than the maximum gap, the
  wrap went in through it and covered the inside too, and the mesh lost the
  flow or gained a second wall. The step is now held, with what to set. In an
  outer domain it is only a warning, as there both sides can be meant.
- **Outer walls of a porous or rotating solid.** Making one of several solids
  a zone turned its outer walls into inner faces too, and the run stopped or
  the walls were missing. With region interfaces between the solids, the mesh
  could also run out and fill the space around the part. Only the faces a
  solid shares with another body are inner faces, and a mesh that leaves the
  part is refused. Check: the mesh has the size of your part.
- **Touching solids as separate regions.** In a tube in a shell, end faces of
  the tube could appear among those of the shell.

**Other meshes that could be wrong**

- **Parts of a STEP file.** In a file with several parts side by side, faces
  of different parts could share one name, so an inlet set on one part also
  reached another, or was missing from the mesh. Every part and face now has
  a name of its own, the one the file gives it where it has one.
- **Porous and rotating bodies on snappyHexMesh.** An imported body made
  porous, rotating or a cell zone got no cell zone in the mesh. It has one
  now, and the mesh check names a zone that is missing. A body thinner than
  a cell gets cells that fit it, and the zone no longer spreads into the flow.
- **Edges and thin fins on snappyHexMesh.** Growing layers could cut off
  edges and corners by up to a cell, and narrow fins could be left out
  without a word. Edges stay, narrow parts get finer cells, and a part that
  is missing is named.
- **Layers on snappyHexMesh.** A wall in a layer group that also named a
  porous or rotating body got no layers.
- **Thin bent pipes.** A thin pipe with a bend could be held back at
  Preparation, as if no space to mesh had been found. It goes on now.
- **Drawn planes, disks and plates.** Drawn to refine the mesh, one could
  become a solid wall across the flow. It is a wall now only when you say so.
- **Sizes and layers on Gmsh.** With layers on, a size given to one volume
  could land on another, and layers of a flow with its openings inside a
  solid could grow into the solid.
- **Regions.** A body added around the fluid point could leave only the
  inside of that body meshed. The point now stays in the space it was put
  in, also after the project is closed and opened.
- **Moved, turned or scaled meshes.** An export could swap the cells of two
  regions, or keep the old distance and axis of a periodic pair. After
  *Mesh → Scale* the old check still counted; the mesh is now checked again.
- **Names.** Names with brackets, colons or letters such as é could lose
  boundaries in an export or stop it, and two names that OpenFOAM reads as one
  gave a broken mesh. Names are kept whole or written in plain letters, and
  two that would be one are refused. A sheet that is left out of a Gmsh mesh
  is named.
- **Stopped runs on several cores.** The pieces a stopped run left could be
  shown and exported as the mesh.

**Work that could be lost**

- **Close, Discard and recovery.** Closing without saving gives back the
  whole project as you saved it: settings, geometry and mesh. An unlock no
  longer changes the saved file. Work recovered after a crash is shown whole
  and stays unsaved until you save it, and values typed but not yet stored
  come back too.
- **Undo.** Undo after an unlock could bring back a mesh of an earlier
  geometry. Undo, Redo and Restore now bring back the mesh, layers, quality
  and steps that belong together, and the next step is made from the mesh and
  edges shown.
- **Redo.** Going back past an unlocked step could empty the Redo list, so the
  newer version of the case could no longer be reached. Only an edit of yours
  empties it now. No run, check or export starts while an Undo is under way.
- **Changing the mesher.** Each mesher keeps its own mesh, runs and quality;
  the mesh of one is no longer shown or exported as that of the other.
- **Export of an older mesh.** After an Undo past the mesh, or a change that put
  it out of date, a script or a connected program could still export the old
  mesh without a word. It is refused now, as in the window.
- **Exports.** Overwriting an OpenFOAM case replaces the mesh and keeps your
  own fields, results and dictionaries; before, the whole folder was deleted.
  An export after a 2D save writes its own mesh into the FoamMesh file;
  before, the file kept the old one. A cancelled export leaves the older file
  as it was. Files written under Gmsh formats go to a folder of yours;
  before, they could be deleted when the project closed.
- **Files in use.** A mesh, a save or an export is replaced whole or not at
  all. When another program holds a file, FoamMesh waits, then says so.

**What works differently**

- **Mesh check in plain levels.** A finished mesh is called Good, Fair, Poor
  or Cannot be used, with one sentence, and the same words appear everywhere.
  Good, Fair and Poor meshes can be exported. Concave cells and thin
  boundary-layer cells no longer count against a mesh. A mesh that lacks a
  region, zone or boundary you asked for is not Good, and what is missing is
  named.
- **Checks after Run to end.** The mesh checks go on by themselves when a whole
  run ends, and Export opens after them. You need not wait: Undo, an unlock or
  the next run stops them. Export then waits for Check & Proceed.
- **Changed defaults.** In a new project *Merge layer faces on one cell* is
  Off, and Gmsh makes one Netgen pass after the volume mesh instead of three.
  The default layer group holds all walls and only walls. The layers proposed
  for Gmsh are thinner where walls meet at a corner. In an older project,
  set *Merge layer faces on one cell* to Off yourself and run Layers again.
- **Threads on Gmsh** starts at 0, which follows the number of cores at the top
  of the window. A 1 now means one thread; before, it meant the same as 0. In
  an older project that shows 1, set 0 to use all the cores you chose.
- **Typed numbers.** A comma is a decimal point, whatever the language of the
  PC. 1,000.5 is still read as 1000.5. In a box for decimals 1,500 can mean
  two things and is not taken: write 1.5 or 1500. What is not a number is not
  taken either; the box keeps its value and says why.
- **Physics preset.** A preset chosen for a new project fills in its settings
  at once. To use another one later, press Apply preset as before. It also
  works past a step that is finished, and it sets the mesher in use: after a
  change of mesher, press it again.
- **Project unit.** Lengths, areas and volumes are shown and typed in the unit
  of the project on every page. A project opens in the unit it was left in.
  Gmsh scripts stay in metres, and the window says so.
- **Surfaces scale with the geometry.** A scale factor for the surfaces alone
  is refused; use Scale on the geometry.
- **Exclude points.** With a region point set, the region point alone decides
  which space is meshed.
- **Older versions.** A project saved by 1.1.19 should not be saved again in
  1.1.18: that version drops the stages kept in it.

**New**

- **Save on the Export page** saves the project with its mesh in one FoamMesh
  file.
- **Open in SU2Flow and Open in FoamFlow.** FoamMesh finds SU2Flow by itself,
  and the purposes you set on surfaces (inlet, outlet, wall and others) reach
  it. Inside Erevnaa.AI both open in their own tab.
- **Exports.** A mesh with a baffle, a fan or a porous sheet exports to SU2,
  and an SU2 mesh made in 2D exports as VTU. A Gmsh mesh in any format can be
  loaded, with its unit.
- **Layers up to a fan or baffle.** In Gmsh, boundary layers grow up to a flat
  fan or baffle that stands on layered walls.
- **Show each step.** When a connected program works in FoamMesh, the window
  can show and hold each change for a time you choose (Preferences).

- **pro-STAR 4 files** can be imported, with their solids. They are read in
  metres; use *Mesh → Scale* for a file in millimetres.

**Meshing**

- **A size far too large, on Gmsh.** A mesh made with cells larger than the
  model was called Good. It is now Poor, and the size to set is named.
- **Solids that touch, on snappyHexMesh.** A rotating or porous zone in one of
  several regions no longer stops the export. An interface between two solids
  needs a region on each side: this is said before the run, with the way to
  get them, and no longer only when the export is refused.
- **Refinement by span on several cores** (snappyHexMesh) stopped the run. It
  gives the same mesh as on one core now.
- **Cells and memory** shown before a run count the regions you refine and
  the gaps refined by span, so the numbers are higher and nearer to the mesh.
  A long thin body is no longer refused for lack of memory.
- **Structured and 2D meshes on Gmsh.** Hexahedral on a 2D section gives
  quadrangles, a wedge of quadrangles may touch its axis, and a flat face can
  be built into a solid. Layers, Automatic sizing and Build solid say what a
  2D section cannot have.
- **Thin layers.** Layers less than half as thick as you asked for are shown
  as partial.
- **Layers in slim parts, on Gmsh.** The automatic first layer leaves room in
  the middle of a pipe or a narrow duct. At the automatic settings a bent pipe
  now gets a sound mesh; before, it could get none. A height you type is used
  as typed.
- **Layers on STL parts, on Gmsh.** Half pipes and similar parts from an STL
  file, with flat faces beside curved walls, are meshed with layers.
- **Packing of parallelograms.** This Gmsh algorithm no longer ends the run.
- **Corners and edges.** The corners of a thin sheet in an STL file stay
  corners on Gmsh. The edges and corners of the outer box are kept on
  snappyHexMesh.

**The window**

- **Large models.** Importing, moving, checking, copying and saving a large
  geometry or mesh runs beside the window, and long work can be cancelled.
  Binding hundreds of CAD faces at once no longer holds the window for
  minutes, and labels on a large mesh no longer use up the memory.
- **Sections and pictures.** A section cuts and fills every body, also those
  made with Build solid. PNG, SVG, PDF and EPS pictures show what the window
  shows: see-through parts, colours, labels, axes and measured lines.
- **Labels and picks.** Labels give the number the mesh file has. A click
  picks only what is on screen, also with a section on.
- **Building and stepping in Gmsh.** A model made only with Build solid can be
  sized, layered, meshed, checked and exported like an imported one. After a
  pass that failed, the next one works again. Step by step gives the mesh a
  full run gives.
- **Bodies that touch.** Touching bodies, in one STL file or in several, are
  told apart and joined over their whole common wall. Bodies that cut into
  each other are refused before the run, with their names.
- **Typed values** stay when you leave a page, and are shown as typed.
- **Names of regions** can be read in full in the lists, and a name typed for
  an interface found by itself is kept.
- **Import of several files.** The message names the file that failed and those
  not imported with it, wherever they stand in the list.
- **Remesh surface** (Gmsh tools) works on flat faces, names its units and uses
  the newest mesh. It stops when the case or FoamMesh is closed.
- **Out of date.** When a setting is changed after the mesh was made, the line
  above the view and the quality bar say so at once.
- **Moving between steps** of a finished case no longer asks you to save.
- **View → Standard layout** no longer holds the window for two seconds.
- **Fluent export** of a mesh of a million cells takes seconds, not a quarter of
  an hour, and works for a folder with a space in its name. The page says when
  the file is written and when the project file is being updated.
- **Help on a locked step.** A click on a setting shows its help there too.
- **Mesh check on several cores.** The problem cells can be shown at once,
  without a second check.
- **Messages** say what is wrong and what to do, and name the steps and
  buttons as the window does.
- **Crashes.** Several causes of a sudden end are mended: opening a second
  case, changing the mesher, closing a form, and some Gmsh passes.

**Known limits**

- In Gmsh, boundary layers cannot grow where a curved fan or baffle touches
  layered walls. Switch boundary layers off for such a mesh.
- In SVG, PDF and EPS drawings, colour just behind a slanted surface can show
  faintly along it. PNG pictures and the window are right.
- In a very flat gap, a few millimetres high over a metre, the automatic
  settings of Gmsh still give a poor mesh. Type a smaller target size.
- A surface merged in an earlier version and split now cannot give each piece
  its old settings back; set them again.
- A project file (.foammesh) with a very large surface still holds it several
  times, so it can be several times larger than the surface itself.
- With the view zoomed inside a model, short ends of hidden edges can show
  at corners.

## 1.1.18 — 2026-12-19

- **Faster exports.** Updating the FoamMesh file no longer repeats work.
  Its final mesh check reuses the check already made on the same mesh, and
  when the FoamMesh file already holds the current mesh and setup it is not
  written again. On a 491,000-cell mesh an export took about 40 s more in
  1.1.17; the first export now takes about 19 s and later exports of the
  same mesh only as long as the format itself.
- **Inside a host application's tab.** When FoamMesh is opened in an
  Erevnaa.AI tab, its title bar shows only maximise/restore (the tab has its
  own minimise and close), minimise does nothing, and the window opens on
  the tab without restoring or saving its own window position. Started on
  its own, FoamMesh is unchanged.
- **Changing the mesher twice.** When FoamMesh runs inside an app that
  redirects its local application data folder, changing the mesher a
  second time made a version that pointed at the previous version's stored
  geometry, and the next mesh run stopped with "the stored copy … is
  missing". Each version now points at its own copy of the geometry.

## 1.1.17 — 2026-12-18

- **Every export updates the FoamMesh file.** Exporting the mesh in any
  format (OpenFOAM case, VTK, CGNS, Gmsh, SU2, MED, UNV, Fluent) now also
  writes the mesh into the project's FoamMesh file, so FoamFlow can open the
  project whichever export you chose. The format you asked for is written
  whatever happens to the FoamMesh file; the Export console says whether the
  FoamMesh file was updated, and why not when it was not.

## 1.1.16 — 2026-12-18

- **User manual in Help.** *Help → User manual* opens the FoamMesh user
  manual in your web browser, with no internet connection needed: every step,
  tool and option, with pictures.
- **Gmsh: element order.** A second-order mesh is now drawn and counted, and
  SU2 readiness finds it. For order 3 and above, a note beside Element order
  says before the run that FoamMesh can neither show nor export that mesh;
  the run keeps Gmsh's own .msh in the run folder. Order 3 and above with
  boundary layers on is refused before the run, because Gmsh 4.15.2 stops
  with a crash when it raises the layer's prisms above order 2; a run that
  stops that way for another reason now says so in plain words.
- **Gmsh: runs say what happened.** A run that made no mesh says so and gives
  the reason, and is no longer announced as meshed. When the run's checkMesh
  finds the mesh not runnable, the run line says so beside "accepted". When a
  step-by-step action fails, the row shows Gmsh's message.
- **Gmsh: geometry and import.** A Boolean built in Build geometry meshes the
  model you see, even when Gmsh renumbers the shapes. A second case in the
  same window gets its own Build geometry, Entities and picks. A file merged
  on the Gmsh model, and the Open/Merge Scale, now say that Generate does not
  mesh them. The import scaling option shows as held at 1. The Script panel
  records the import and the run. Run script, Plugins, Analyse mesh quality
  and CVT Remesh work on a finished case.
- **Gmsh: options, sizing and export.** The Gmsh options list counts options
  set elsewhere and gives the option name the room it needs. Options stored
  in Generate reach the Export page. A UNV or CGNS format Gmsh cannot write
  is refused before the write, with the reason. Size at points and the size
  field tables show rows set outside the window. A Frustum field keeps its
  inside size across the cone, and Box, Ball, Cylinder and Frustum fields are
  drawn in the viewport. The BoundaryLayer field's help says which settings
  it reads. Priority, which did nothing, is no longer shown, and the formula
  box is as wide as the form. A further quality limit now counts toward the
  verdict. Entity control rows typed in the window are saved and reach the
  mesh, and a Recombine row uses the recombination algorithm you chose; its
  help says that the angle, measured with Gmsh 4.15.2, changes no mesh. A
  periodic rotation that maps the domain onto itself is refused, and the
  run's own record says why.
- **Gmsh: Generate step by step.** Partition no longer fails with "Unknown
  element", and the stage table counts what the viewport draws, the same as
  the Mesh statistics line.
- **Wrap.** A preview or wrap the wrap refuses explains itself in plain
  words. A gap smaller than the maximum gap now stays closed, so the
  wrapped surface can go on to the next step.
- **snappyHexMesh.** A region seed placed on a wall can no longer be kept.
  A span refinement bound to a drawn box, sphere or cylinder is refused
  when you set it up, instead of failing later at Generate grid & Proceed.
  The refinement outline shows volume distances. A refinement group bound
  to no geometry says so on its own row. The help for Max local cells says
  what the setting does.
- **Quality.** Run checkMesh saves the page first, so a limit you just
  typed is the one used. The checkMesh limits stay editable on a locked
  Quality step, and a new check judges the same mesh again without
  unlocking anything.
- **Refusals stay on screen.** When a run is refused, the reason stays on
  the line beside the Console after its box is closed.
- **Smaller fixes.** Proceed on an empty Geometry step no longer locks it.
  A new version or copy of a case is no longer disturbed by the autosave
  writing at the same moment.
  Fold headings, the Structure step's button rows and the Entities dock fit
  their space instead of being cut short. The Layers notes and filter name
  the right things. The section panel closes when sectioning is turned off.
  Bounding boxes and Fit to visible work on a meshed case. The Gmsh
  visibility buttons say what they hide. Menu paths are written one way
  across the window.

## 1.1.15 — 2026-12-15

- **Open in FoamFlow / SU2Flow.** The project file is no longer one of the
  Export formats. The Export page has one button, *Open in FoamFlow* for an
  OpenFOAM target or *Open in SU2Flow* for an SU2 target. It writes the
  hand-off, saves the `.foammesh` with its mesh and starts that program on it.
  The program is found from the path you gave before, `FOAMMESH_FOAMFLOW` /
  `FOAMMESH_SU2FLOW`, or the usual install folders, and asked for once if it
  is not found. The local API has `case.open_in_flow`.
- **Rotating zones drawn in FoamMesh.** A cylinder zone with a cell zone now
  writes its `cellZone` in snappyHexMeshDict as well as its face zone. A
  rotating zone (MRF or sliding) drawn as a cylinder adds a rotating part to
  the set-up data: centre, axis, radius and height. The hand-off links that
  part to its cell zone.
- **A quieter window.** Instruction paragraphs moved behind an (i) hint or a
  fold, so each page shows its fields and results. Every control that shows
  more settings is now a fold: Advanced, Expert, More Gmsh options and the
  Gmsh tool tiers. Fields line up on one column across stacked panels. A card
  behind a fold no longer repeats the fold's title.
- **Smaller fixes.** Preparation *Details...* opens on a summary tree, not raw
  JSON. The Refinement page no longer says it is locked behind itself. Base
  grid shows its six background faces as one list and fits a 1280x800 window.
  Distance refinements show lengths, not long decimals. The SU2 readiness
  table drops OpenFOAM's console chatter. On the Gmsh route, the Quality line
  names only the tier that route uses. Run SU2 readiness is a button beside
  Run checkMesh. The mesh-size line updates once a geometry is imported.

## 1.1.14 — 2026-12-12

- **Get started.** FoamMesh opens on an empty window with a Get started box:
  make a new case or open one, and the case starts when you press Create. The
  start-up recovery question is gone. The title row holds the case name, the
  mesh settings, and CPU and RAM meters; every step's settings column has the
  same width.
- **The base grid's fine zone.** Between two positions you choose, the base
  grid is fine, as cubes in steps or as graded bands, with handles in the
  viewport on every side; the page says the size the bands reach. A grading
  that would fill the coarse far field is warned about.
- **Base-grid lines.** Base grid > Grid lines shows the grid on one slice or
  three, moved with the mouse.
- **Gmsh size patterns.** Seven ready-made size patterns, chosen by name and
  written as Gmsh formulas.
- **Set-up data.** The set-up data a hand-off carries for FoamFlow can be
  read, edited and checked on its own sheet.
- **Moved models.** A moved or rotated geometry moves as one (solid, seeds,
  edited body), meshes in place on both engines, keeps fused face names and
  periodic pairs; a mesh transform after a parallel run moves every piece, and
  Restore puts the axis back.
- **CAD repairs** are what both meshers read, never crash, and undo gives the
  solid back.
- **The local API** opens any `.foammesh` file and has a route for every new
  control above.
- **One `.foammesh` file.** Export > FoamMesh file updates the project file you
  have open, and no second `.foammesh` is written. FoamFlow opens that same
  file. A case that was never saved is saved first. A `.foammesh` that cannot
  be opened now says what is wrong with it, and a mesh-only `.foammesh` from
  1.1.13 or older opens as a new untitled case with its mesh. When you mesh
  the case again, the next save sets the earlier export aside (one old copy
  is kept in the file), so FoamFlow is never handed a mesh the case no longer
  has; export again to hand it the new one.
- **One place to say where OpenFOAM and Gmsh are.** Preferences > OpenFOAM
  runtime now holds the WSL machine (found by FoamMesh, or the one you name),
  its user, OpenFOAM's bashrc, the Python that has Gmsh and the most cores Auto
  may take. **Validate** says what is missing in the machine shown and why, and
  stores nothing. A change counts at once: the menus follow without a restart.
  With nothing set, FoamMesh works as before. The local API has the same
  setting: `application.solver_environment.get`, `.set` and `.validate`.
- **Linux.** Give the path of OpenFOAM's `etc/bashrc` and FoamMesh reads it
  before every OpenFOAM call; OpenFOAM need not be on `PATH`.
- **Set for one start.** `FOAMMESH_EXEC_MODE`, `FOAMMESH_WSL_DISTRO`,
  `FOAMMESH_WSL_USER`, `FOAMMESH_OPENFOAM_BASHRC`, `FOAMMESH_MAX_CORES` and
  `FOAMMESH_ENVIRONMENT_MANAGED_BY` win over the stored setting until FoamMesh
  closes, and are never stored.
- **An environment another program looks after** is used and never changed:
  nothing is installed or copied into it, and a message about a missing part
  says where that program repairs it.
- **WSL's own memory limit is counted.** A Gmsh mesh that needs more memory
  than WSL may use is refused before it starts and snappyHexMesh is warned;
  the message names the limit and where it is set.

## 1.1.13 — 2026-12-09

- **Choose the route when a project starts.** The new-project dialog asks
  for the target solver and the meshing method; both can still be changed
  later from the Mesh settings sheet.
- **Mesh settings sheet.** The Mesh setup step is now a settings sheet with
  its own toolbar header. Mesh size sits on the sizing step behind a fold,
  and the run diagnostics moved to Help → Diagnostics.
- **CAD facet error per body.** FoamMesh measures how far each CAD body's
  facets lie from the true surface, warns when they are coarse, and lets you
  edit each body's deflection and tessellate again.
- **One project file per saved version.** A saved version is a single
  `.foammesh` project file under `<project>/FoamMesh/<model>-vN.foammesh`,
  holding the state, geometry, mesh and the last exported hand-off.
  Double-clicking a `.foammesh` file opens it in FoamMesh.
- **Zones and region interfaces.** Cell zones, sliding interfaces, jump
  surfaces (fans, porous sheets) and periodic pairs are carried to the
  OpenFOAM and SU2 exports; on SU2 each pair is checked face for face and
  the result is written in the hand-off.
- **Windows logoff and shutdown.** Ending the Windows session with FoamMesh
  open is an orderly end, not a crash; unsaved changes stay in the autosave
  journal and are offered at the next start.
- **FoamCAD models open in FoamMesh.** A FoamCAD model (`.foamcad`) can be
  opened from the import dialog, the Gmsh import panel, drag and drop,
  `FoamMesh.exe --import <file>` or Windows' "Open with". When a FoamMesh
  window is already open, the file goes to that window. The model is loaded
  in one step, with nothing asked: surfaces with their boundary types,
  bodies as fluid or solid regions with their inside points, periodic pairs
  and region interfaces. Gmsh takes the model's BREP, snappyHexMesh its STL
  set. FoamMesh checks each pair again and shows FoamCAD's result beside its
  own. Loading the same model again updates it by FoamCAD id and asks only
  where you and FoamCAD both changed a value. Changing the meshing method
  later takes the other route's geometry from the same file. FoamCAD's size
  values fill empty sizing fields as proposals, shown with `*` like
  FoamMesh's own.
- **FoamMesh file export.** The Export step can write the mesh as one
  encrypted FoamMesh file (`.foammesh`) for FoamFlow, holding the OpenFOAM
  mesh and its hand-off manifest.
- **Region interfaces on snappyHexMesh.** A curved interface between two
  regions (such as a rotating zone's cylinder) is now oriented by the cell
  zone of one of its regions, so the export couples it. Free-standing zone
  faces are switched off for such a mesh, and the change is shown with your
  setting beside it. The Export note names region interfaces as such.
- **Gmsh region interfaces.** A side of a non-conformal interface made of
  several faces under one boundary name (a cylinder's side and two ends) is
  coupled as one side.
- **Runs and the window.** A run opens the rows it works on and settles
  their confirmations; a command run inside another keeps the outer
  command's identity in the event record.

## 1.1.12 — 2026-12-04

- **Dialogs fit the screen.** Every dialog, pop-up and tool window is kept
  inside the free area of the screen it opens on. One taller than 70 % of
  the free height opens at that height and scrolls, and none opens partly
  off screen, at any display scale.
- **Message boxes.** Error, question and restore messages use the full
  width of the box beside the icon instead of a narrow column. Button names
  say what they do, so the text no longer has to explain them. Messages no
  longer show internal names or raw time stamps, and "Unlock and discard"
  lists only the steps it really discards.
- **Typed values are number boxes.** Lengths, angles, factors and points
  that were free text are now number boxes with their range and unit:
  Split by angle (1 to 179 deg), camera pose rotations (-180 to 180),
  export thickness and origin, mesh scale, translate and rotate, the Add
  and Edit volume shapes, far field, periodic pairs, regions and exclude
  points. A point is one X Y Z row with the unit once. A shape that cannot
  be meshed (a zero radius, a zero normal, a box with no volume) is refused
  under its fields while you type, and the same rule is applied when a
  shape is saved. A coordinate too long for its box is rounded to fewer
  figures at rest, never cut; the stored value is unchanged.
- **Numbers read as numbers.** Bounds, extents and mesh info show rounded
  values, and a value that is 0 shows as 0, not 2.2e-17. The mesh check
  dashboard and mesh info show tables with local times.
- **Mesh quality parameters.** The limits stand in two columns headed
  Strict gate and Relaxed gate, so the dialog opens about 420 px tall
  without scrolling. Each limit is a number box that accepts only its
  range. Where OpenFOAM has a switch-off value, an Off tick sets it.
- **Volume controls and step editors.** Labels stand beside their fields,
  and the target size is an "Auto (global)" tick beside a length box. Table
  headings are no longer cut.
- **Start window and new projects.** The start window is wider and shortens
  long paths in the middle, with the full path in a tool tip. The "Will be"
  line shows the whole project path. Names Windows cannot use as a folder
  are refused.
- **Pop-ups.** Save view as, Gmsh tools, Notifications, Check highlights
  and Show elements fit their content without sideways scrolling. Gmsh tools
  opens with its groups folded. In the CVT remesh panel, surfaces are picked
  as chips, and a tag the model does not have is marked red. Run details
  is as tall as the tab in front: Last run no longer keeps History's height.
- **Preferences, About and Licences.** Preference tabs are sized to their
  content. About shows its description as wrapped text, and the Third Party
  notice is rendered rather than shown as raw Markdown.
- **Help.** Help > What this step is for explains the current step at a
  readable width. The command palette lists the steps in order, 1 to 11.
- **Local API.** New routes reach the controls the dialogs gained:
  `geometry.shape.check`, `geometry.transform.draft`,
  `geometry.construct.read`, `.apply`, `.add` and `.start_over`,
  `geometry.import.split_angle`, `window.camera_pose` and
  `application.window.open_error`. `snappy.region_seed.placement` gains
  `open` (as Add, or as Edit on a region) and `close` (as Cancel), so the
  seed editor's move, nudge and Section through the seed can be reached.
- **Shell intersection check.** The installed FoamMesh now runs the check
  for interpenetrating shells. It used to start a second FoamMesh instead,
  which never ran the check and made the next start report that FoamMesh
  had closed unexpectedly.
- **Edit geometry.** "Unlock and discard" now unlocks the Geometry step on
  a case with no meshing engine chosen yet. The step's lock was released,
  but the page went on reading Locked until the footer's Unlock was pressed.

## 1.1.11 — 2026-12-02

- **One title row.** The window has a single 32 px row at the top: the
  FoamMesh icon, the File, Edit, Mesh, View, Settings and Help menus, the
  case name, and minimise, maximise and close. It replaces the separate
  Windows caption and menu bar, on Windows and Linux. Dragging the row moves
  the window, a double click maximises it, and the window edges resize it.
  Set `FOAMMESH_NATIVE_TITLE_BAR=1` to keep the system's own title bar.
- **Smooth, uniform corners.** Every panel and toolbar over the 3-D view (the
  settings sheet and its folded tab, the top toolbar, the right tool rail,
  the parts chip, the legend, the pop-ups and the console) now has the same
  6 px corner, and its edge pixels are blended against the view's background
  in both themes. The stair-stepped corners and the stray light or dark
  corner pixels are gone. The top toolbar is a rounded bar, not a pill.
- **No edge lines.** The thin outline that stood in for a shadow around the
  floating panels is removed, as is the pale outline on the parts chip and
  the toolbars in the dark theme.
- **Console.** The console card is rounded on all four corners, open and
  folded. It keeps a gap under it and the same 6 px gap on both sides as the
  other overlays, so it no longer touches the settings sheet or the edge of
  the view. The black band above it and the squared top corners are fixed.
- **Menu bar.** The menu titles fit their row again.
- **Tool rail.** Switching the theme while FoamMesh is running no longer
  makes the rail's buttons grow, sit off centre and get cut at the right.

## 1.1.10 — 2026-12-01

- **Gmsh and the import-unit pin.** Unlocking the Export page's target unit
  (for example to MM) no longer makes Gmsh mesh the model in that unit while
  the page sizes stay in metres. That made a mesh about 1000 times finer than
  asked, and a run that never finished or could not be published. Gmsh now
  always meshes in metres. The pin sets the unit of your own files: your
  `.msh` and the files you write from the Export page are scaled to it, and
  the OpenFOAM and SU2 files stay in metres. A batch run for OpenFOAM with a
  millimetre pin now publishes a polyMesh in metres, and the hidden copy it
  is built from is never parametric or split into partitions.
- **Gmsh with a generated farfield on an STL.** A surface import (STL, OBJ,
  PLY) has no solid to cut a farfield from, so a Gmsh run with the generated
  farfield ticked is refused before it starts, with what to change, instead
  of meshing the inside of the body.
- **Gmsh.** The domain seed follows the region point you placed. The
  step-by-step session uses your saved Options defaults and start-up `.opt`
  file, and skips the Netgen optimiser on models with embedded internal
  faces, as the batch run does. Cyclic sides are named correctly on a case
  with two geometry files. An anisotropic metric keeps the volume target
  sizes and the automatic size field. Fillet radii and chamfer distances
  follow the display unit. `.brp` and `.rle` files open as BREP. The Gmsh
  setup step is in the Settings menu on every route, and its dialog answers
  every failure instead of staying on "Working...".
- **snappyHexMesh layers.** A run that never opened the Layers page still
  grows the default wall layers. With the first-layer-height mode, the group
  editor hides the sizing that mode replaces. Running the snappyHexMesh stage
  alone grows no layers while Layers is skipped. Cancel stops a Run to end
  between its jobs.
- **Locked mesh.** Surface relations and interface pairs are locked with the
  published mesh, like the rest of the geometry.
- **Viewport.** The deviation view belongs to its case: closing a case or
  meshing again clears it, a tolerance typed for one case does not carry to
  the next, and ticking a deviation surface no longer blocks the window. The
  origin axes and Align behave like their toolbar buttons, and the view
  snapshot reports what the window shows.
- **OpenFOAM export.** A 2-D multi-region export collapses each region's axis
  edges. A failed export removes what it wrote. After an unlock the Export
  page's OpenFOAM export is listed and flagged stale like the others.
- **Local API.** `foammesh serve` refuses a non-loopback `--host` unless
  `--allow-remote` is given. Sessions expire after 4 hours idle, outstanding
  handshake challenges are capped, and the event WebSocket takes the token
  only in the `Authorization` header. Parameters that are not an object
  answer 400. Gmsh export writes pass the same checks as the window's. The
  plan routes are removed.

## 1.1.9 — 2026-11-17

- **Updated runtime.** FoamMesh now runs on Python 3.14 with Qt 6.11
  (PySide6 6.11.1), VTK 9.6.2, NumPy 2.4 and HDF5 1.14. These are the same
  versions FoamFlow uses, so the two apps share one set of libraries.
- **Pixi environment.** A source checkout can be set up with
  `pixi install` from the locked `pixi.toml` / `pixi.lock`;
  `requirements.txt` and `constraints.txt` are generated from the same lock
  for pip users.
- On Windows, FoamMesh loads the system ICU library before Qt, so Qt 6.11
  starts inside a conda or Pixi environment that has its own ICU.
- Unused dependencies were removed (thermo, meshio, openpyxl, xmlschema,
  tables, pyqtgraph, bidict).

## 1.1.8 — 2026-11-17

- **Large meshes and long runs.** Mesher stages have no time limit by
  default, and the snappy cell limit is set by the memory you have rather
  than a fixed 100 M cap; a limit that is reached is reported as a warning.
  The memory check reads the WSL machine's own figures and no longer counts
  its memory twice. A parallel Run to end gathers the mesh once, at the end,
  and each stage's mesh is kept once, with recovery points pruned to the
  latest.
- **A smoother window.** Hover and pick, menu refreshes, disk reads,
  local-API requests and WSL calls no longer run on the window's thread.
  A 500-body import or close no longer freezes the window. Field edits
  update the page in place instead of rebuilding it or reloading the mesh.
  Opening and closing many projects in one session no longer grows the
  window's memory.
- **One Refinement row.** Surface features, Castellation and Snap are now
  one Refinement row in the snappy workflow.
- **snappy layers by first-layer height.** Layers can be sized by the height
  of the first layer as well as by a relative thickness.
- **Gmsh boundary layers.** Layers thin only where they fold, grow in every
  volume asked for, and carry across where unlike layer stacks touch. A
  layer that was asked for but not grown shows in the verdict. Patch names
  follow the far-field cut and contact fusion, and a split face keeps its
  name on both halves.
- **Gmsh pick tool.** Select on release, Ctrl+click to toggle, Ctrl+drag box
  select, click on empty space to clear, u or Backspace to undo, x and
  Shift+x to hide and show, with a hover tip and numbered picks. Structured
  meshing gains transfinite curve rows (elements per curve, law, coefficient,
  reverse).
- **Working-case format.** The working case is written as ASCII at 12 digits
  or as binary, from one setting; every reader reads both, and Export
  converts binary.
- **Geometry and interfaces.** Overlapping closed bodies are reported before
  Generate. A nested body typed solid is meshed as its own volume on the
  Gmsh route. Interfaces are named after the tree's body names. Cyclic and
  periodic pairs match within STL precision, and layer strips across a cyclic
  pair are snapped onto each other. A Gmsh polyMesh no longer keeps edge
  tetrahedra with two boundary faces, so a baffle duct passes checkMesh.
- **Clearer messages.** A cancelled run says it was cancelled. Refusals name
  the row, surface or layer group to change. Unlock says what it deletes
  and what it keeps. A run started from anywhere shows on the run strip and
  status bar.
- The local API has a route for every window control added since 1.1.4,
  including the footer and the viewport pointer.
- **Known issue.** On the Gmsh route a layer stack that folds in one place
  only can still lose layers there.

## 1.1.7 — 2026-10-29

- **Region interfaces find the walls they touch.** In Edit surface, choosing
  a region interface now offers **Pairing: Automatic** or **Manual**.
  Automatic finds the walls of other bodies this surface touches and pairs
  them: conformal cuts the shared triangles into one `<a>_to_<b>` surface,
  non-conformal keeps both walls and pairs them, each body its own side. The
  dialog says which walls it will pair, and why any cannot be, before
  anything changes. Manual is the old choice of surfaces.
- **Pair touching walls** replaces Split interfaces on the Geometry step. It
  pairs every touching wall in the case at once, conformal or non-conformal,
  after a preview.
- Every body is now offered as an interface side, seeded or not (before, only
  "Surrounding" could be chosen on a case with no region seeds yet).
- Three or more bodies in a row (coaxial tubes) are cut in one step; the
  second cut no longer fails with `missing parameter 'body1+body2'`.
- Splitting a surface that was already paired drops the old pair instead of
  leaving it pointing at a surface that no longer exists.

## 1.1.6 — 2026-10-29

- **Gmsh no longer stalls on long imported surfaces.** A long patch of an
  imported STL -- a tube wall, or a body split by angle -- could be mapped so
  stretched that Gmsh left invalid surface elements on it, and the run then
  stayed in "meshing 3D" without finishing. The run now reads Gmsh's own
  invalid-element report and remeshes the surface with each patch cut into
  smaller pieces, keeping the first result with no cell under the quality
  floor. Patch names are unchanged; the run log says which size was used.
- The 1.1.5 known issue (Gmsh stays in "meshing 3D" on a body split by angle)
  is fixed.

## 1.1.5 — 2026-10-28

- **Region interfaces between three or more bodies.** Split interfaces now
  names both bodies each shared wall joins, and gives each body a seed point
  inside it. Before, a hot fluid / pipe wall / cold fluid stack was recorded
  as pipe-to-surrounding twice, and the export refused the finished mesh.
- **Each side of an interface is found in the mesh**, by name, by the solid
  typed on the Gmsh route, or by the region seed inside it on snappy. A run
  whose interface sides do not name two different regions is refused before
  meshing, with the remedy.
- **Known issue.** On the Gmsh route, a body split by angle can leave a
  ring-shaped end face that Gmsh cannot mesh cleanly, and the run then stays
  in "meshing 3D". Cancel it, and mesh the body without the angle split.

## 1.1.4 — 2026-10-26

- **The Gmsh route is a complete mesher, for OpenFOAM and SU2.** It runs on
  FoamMesh's own Gmsh 4.15.2 build, copied into the WSL distribution that
  already holds OpenFOAM. Options take the kinds and limits Gmsh gives them,
  and your `.msh` is written in the version and encoding you picked.
- **Surfaces have a purpose.** Each surface is an outer boundary, an internal
  face, a baffle, or a conformal or non-conformal interface between regions,
  and periodic pairs are checked for contact. The Edit surface dialog, the Run
  refusal and the stage report give the same reason and remedy. Edit surface
  says when a locked step is why it did nothing, and its notes are no longer
  cut off.
- **Geometry builder, sweeps, mesh actions, size fields and plugins** on the
  Gmsh route, and the viewport draws every Gmsh display option.
- **The local API.** An operation given a missing or mistyped parameter
  answers a coded 400 that names it, never a bare 500. Operations without a
  written schema now list the parameters they read.
- **Medit (.mesh) export is retired**: Gmsh 4.15.2's writer crashes on some
  meshes. Export .msh, .su2, VTK or polyMesh instead.
- **Known issue.** When Windows draws FoamMesh on an integrated GPU while a
  discrete one is present, Volume view can refuse a volume mesh with "no
  internal volume". Set FoamMesh to High performance in Settings > System >
  Display > Graphics, or use the discrete GPU's display as the main one.

## 1.1.3 — 2026-10-21

- **The local API answers only trusted clients.** The access key in the
  discovery file (or `serve --token`) now only pairs: a client must answer a
  signed handshake (`GET`/`POST /api/v1/handshake`, Ed25519) before any other
  route or the event stream answers. A stock build trusts only the keys it
  ships with.
- **Every window control over the local API.** View modes, back and forward,
  fit to selection and saved views; deviation and its settings; feature
  edges, worst and failed cells; colour scale and colour-by; section,
  explode, mesh lines, background, element display, parts display mode,
  isolate and show all; snapshots (PNG or SVG, written to the case's
  captures folder). New routes read the Console (`/console`), the status
  line (`/status`) and a job's log (`/jobs/{id}/log`). A trusted client can
  close the window's case, saving or not.
- **Work sent over the API shows in the window.** A mesh run sent by a
  program is drawn when it finishes, and its lines appear in the Console.
- **Run records.** A snappy run has its own name, status, job id and one
  `run.log` holding every stage; a Gmsh run says it published and which job
  ran it.
- **Fixes.**
  - Deviation keeps its colouring across re-renders; one scale, a labelled
    clipped top and the tolerance shown against it.
  - Snapshots follow the view on screen, draw the ticked overlays and the
    worst-value labels, and no longer hold the window.
  - The Snapshot popup opens under its button; Geometry view draws the
    imported geometry; isolating the only selected part hides nothing.
  - The View mode box names the view the legend shows; Measure marks its
    picks and shows the distance.
  - Part colours survive a display mode change.
  - Gmsh element order 1 to 3 can be chosen.
  - The snappy step that adds boundary layers is named Layers.
- **Connections (off by default).** Settings > Preferences > Connections lets
  programs on this PC work on the case open in the window, through the
  FoamMesh API on 127.0.0.1 only, with a new access key each start. A program
  that starts FoamMesh can ask for it for one run with `--api-attach`. The
  status bar shows while it is on, and a click there turns it off.
- **`foammesh serve` needs a token and an allowed folder** (`--token`,
  `--allow-root`), and refuses to start without them.
- The scripted `foammesh journey` recipes are no longer part of the public
  release.

## 1.1.2 — 2026-10-18

- **A faster start.** A FoamMesh splash shows within half a second of launch
  and the main window opens in about 2.3 s (was 2.7 s). Quitting closes the
  app in under 2 s.
- **Pinning is immediate.** Pinning or unpinning the settings column now
  answers in under 0.3 s, with the view laid out and drawn once.
- **Viewport tools.**
  - The colour-scale card can be moved and widened, and its metric name and
    limit tag no longer collide.
  - Deviation is shown with one colour map: the legend, the card's histogram
    and the caption read the same unsigned distance.
  - Parts shows ten parts before it scrolls, and is opened from its rail
    button.
  - The cut plane and section are one tool with a readable panel.
  - The display tools sit on the rail as tools of their own.
  - The origin axes are scaled to the model (0.4 of its smallest side).
  - Feature edges draws the boundary's own edges on any mesh, and Show
    elements says why when it draws nothing.
- **Fixes.**
  - The console and the settings column minimise and come back reliably.
  - Drop-down menus open beside their buttons.
  - No dark corners on the floating bars, and no white line above the
    console in the light theme.
  - Switching theme holds the window under a second, and opening a case
    builds only the page it shows.
  - No console windows flash open when tools run.

## 1.1.1 — 2026-10-17

- **A viewport-first window.** The 3-D view takes most of the window. Its tools
  float over it on folding edges (a top bar, a bottom bar and a side rail),
  each of which can be pinned open. Settings sit in one column beside the
  view, and the step tabs carry each step's state and figures.
- **Viewport inspection.** Deviation colouring measures the walls against the
  reference geometry, in millimetres and with the run's own tolerance. The
  corner triad and the origin axes are separate controls. Worst cells, failed cells, fidelity
  and a cell inspector are reached from the viewport.
- **Gmsh as a mesher in its own right.** The native Gmsh 4.15.2 controls and
  every Gmsh output format are exposed, not just those an OpenFOAM case needs.
- **Themes.** Light and dark themes are drawn from one token set. Icons are
  tinted to the theme and mesh lines follow it.
- **Fixes.**
  - Imports, mesh loads and the post-run mesh record run off the GUI thread,
    so the window keeps answering while a large model loads.
  - Failed cells works on a reopened case whose mesh check wrote cell sets.
  - The side-rail buttons no longer overlap at start-up, and their icons are
    drawn with a readable stroke.
  - The Parts chip opens on any press inside it, and pressing an open
    panel's own button closes it.
  - Display rows show when they are on, and clicking a row's label toggles
    it.
  - The origin axes' X/Y/Z labels are small and coloured.
  - VTK no longer logs "Too many props" on hover picks.

## 1.1.0 — 2026-09-26

- **Detect the fluid regions.** Domain & regions asks how many fluid regions
  there are and whether the flow is external, then finds every space the
  surfaces close off. Each space is listed with its volume, its distance to the
  nearest wall and a colour; tick the ones to keep, rename or retype them, and
  Accept all applies them in one undo step. When the count asked for is not
  what the geometry holds, the panel says so and offers the count it found, or
  the outside as external flow. A thin closed space is listed and flagged, not
  dropped.
- **The domain box is drawn.** The snappy domain box is resolved once from the
  base grid and drawn on Domain & regions, so detection and the mesh work on
  the same box. A domain made of several blocks (an L shape) is judged block by
  block.
- **A region is a volume you can see.** While a region is edited, the space its
  seed will mesh is drawn as a translucent volume in the region's colour, and
  each region is labelled in the view with its name and volume.
- **Drag the seed.** The regions editor no longer blocks the viewport. A
  region's seed is a handle: drag an axis arrow, a plane or the centre;
  Alt+Arrow nudges it one step (Shift for ten), Ctrl+Z undoes a move, and the
  readout says whether the seed is inside the space it names. The seed casts
  shadows on the walls behind it and can be placed on a section plane. A
  snapped or detected seed never lands on a mesh face.
- **Two seeds in one space are caught.** A launch refuses two regions whose
  seeds sit in the same space when a finer check confirms it; a case the
  detection cannot settle is a warning, not a block.
- **On Gmsh, the solids are the regions.** A CAD model's solids are drawn in
  their region colours on the Volume controls step and listed with their type
  and volume; each included solid is meshed as its own cell zone named after
  its region. A two-solid STEP (a pipe inside a jacket) meshes as a
  conjugate-heat-transfer case with no seeds to place. With the far-field box
  on, the solids are shown as the obstacle the box cuts out.
- **Fixes.**
  - A single STL whose regions share faces (a pipe inside a jacket) is read as
    those regions instead of being refused as not closed, on snappy; Gmsh
    names the remedy.
  - Concave cells alone no longer fail a snappy mesh; they are reported as an
    advisory note and the mesh is runnable.
  - Gmsh boundary layers on all eligible walls include the faces a STEP import
    left unnamed; an unnamed solid region is named `solid_N`.
  - A whole-pipeline run passes the same seed check as a single-stage run.
  - External flow round a closed body no longer reports a false count
    mismatch, and a base grid flush with a round body no longer splits the
    outside into pockets.
  - The regions table, the detection review and the docked region editor fit
    the settings column under the theme.
- **Known limitations.**
  - Overriding a region clash is available from the command line only
    (`allow_region_clash`).
  - Detection works on a voxel field and is approximate in very narrow
    passages; a region that runs through one may be proposed as two.

- **Viewport.** A region picker and a selectable parts list show one region or
  several; Fit to selection frames only what is selected, and Back/Forward
  history follows every fit and is cleared when another model loads. Mesh
  lines have an opacity, colour and width control in the toolbar and the
  display panel. A section plane moves when its origin handle is dragged
  along its normal, and a locked plane keeps moving for the whole Ctrl+drag. The
  background colour can be reset to the theme.
- **Comparing the mesh with its geometry.** Deviation from the loaded geometry
  is painted on one symmetric scale with a titled legend, a histogram and the
  share of faces within a tolerance. Poor cells are coloured on a scale over
  their band, drawn in front of the surfaces behind them.
- **Render quality.** View > Render quality offers Performance, Balanced (the
  default) and Quality. See-through geometry is anti-aliased again, and the
  lighting shows the shape of curved parts. Performance is 40-50 % faster than
  before on meshes of 100k-200k cells.
- **Menus and settings.** Settings opens one Preferences dialog. The Parallel
  menu is gone; Meshing resources in the workflow is the only core count. Dead
  and duplicate menu entries were removed, Redo and Close have standard
  shortcuts, and Undo is locked while a batch writes the case.
- **Workflow.** Quality verdicts name the check that produced them, the
  outline ticks finished steps, and a snappy stage's mesh appears in the
  viewport as soon as that stage finishes.
- **Advice when a mesh fails.** A skewed or non-orthogonal snappy mesh is told
  that finer cells help; layers that were not grown are told what to change; a
  Gmsh refusal with Optimize off names Optimize, not the repair pass.
- **Mesh > Scale, Translate and Rotate** open on a cold WSL start (the first
  one can take about 20 s while WSL starts; later ones open in under half a
  second), and Scale takes a single factor such as 200.
- **Viewport toolbar.** The toolbar holds tools rather than readouts: the
  whole-mesh cell count and the model size are shown on the overlay card, and
  the count returns to the toolbar only while a section is cut. The
  background is one button, painted with the current gradient, whose menu sets
  the top and bottom colours or resets them. Smaller buttons mean fewer tools
  go into the ⋯ menu (none at a 1600 px window).
- **Section plane.** The plane now goes through the model on screen. It used
  to stay at the centre of the first model opened, and could miss a later
  model altogether. Hidden, switched-off and empty parts no longer move it, and
  the cut stays visible while the plane is dragged or the view is turned.
- **Finding OpenFOAM and Gmsh.** On its first start FoamMesh looks through
  WSL for OpenFOAM 13 and Gmsh instead of assuming a distribution called
  `OpenFOAM13Runtime`. It tries `foamuser` first, then each distribution's
  own user, and Gmsh runs wherever OpenFOAM was found. Settings > Preferences
  has Find automatically.
- A mesh changed outside FoamMesh is no longer credited to the run that made
  the previous one, and a single-region mesh no longer reads "in 1 region ()".
- A timed-out runtime probe no longer leaves a `.pid` file in the folder the
  app was started from.

### Crash resilience

- **The window keeps going when a tool fails.** Mesh checks, the mesh
  preview, CAD import and repair, and Gmsh/MED/UNV/CGNS export run in a
  separate worker process with a memory cap. A worker that crashes or runs out
  of memory fails that one task with a reason and a Retry; the window and the
  mesh stay.
- **Big meshes.** Above 200,000 cells the viewport shows the boundary surface
  (simplified above 2 million triangles) and offers Load full volume. When a
  preview would not fit in memory the outline and patch list are shown instead,
  with Try again and Build anyway. Heavy tasks wait their turn rather than
  running together, and a check too big for the machine is refused up front
  with its estimated size. Reading a large mesh is about three times faster and
  uses about a quarter of the memory.
- **Lost WSL connection.** A job whose WSL connection drops says so, leaves no
  OpenFOAM processes behind and restores the previous mesh; Retry runs it
  again. A status bar shows when WSL stops answering and when it is back.
- **Crash reports and recovery.** If FoamMesh ever does close unexpectedly it
  writes a crash dump and a log, shows a banner at the next start, and offers
  to restore unsaved edits from its autosave journal. A job interrupted by a
  crash is recovered before a new one can start.
- **Graphics.** A graphics driver reset leaves a placeholder with Recreate
  viewport instead of closing the app; after two drawing crashes in a row
  FoamMesh starts in a safe mode (`--safe-mode`).
- **Installer.** The installer now asks for administrator rights, so it can
  switch on Windows crash dumps for FoamMesh.

### Sections, locked steps and OpenFOAM 13 controls

- **Rename always answers.** Right-click > Rename on a geometry row opens the
  rename dialog, straight after an import, a split or a re-tessellation too,
  and a box, sphere or cylinder added on the Geometry page renames like any
  other surface. When a rename cannot go ahead (nothing selected, several
  rows, a row no longer in the case) a message box says why, instead of a
  note under the list that was easy to miss.
- **A removed layer group stays removed.** Deleting the last snappy layer
  group leaves the list empty; Walls no longer comes straight back. Remove
  deletes the group that is highlighted, even after the rows have moved. A
  group the case refuses to remove keeps its row and a warning says why. On
  Gmsh, unticking every layer surface stays unticked, and All eligible walls
  says that it locks the list.
- **Proceed after an edit meshes again.** Go back to a meshed snappy step,
  change it (on its page, in a refinement, size-field or layer table, or on
  the older per-stage pages) and press Proceed: that step is meshed again
  with the new settings. A save that changed nothing keeps the mesh, a
  second quick press of Proceed joins the first, and meshing again marks
  every quality check that judged the old mesh as out of date, so Export
  never follows a report about a mesh that is gone.
- **Gmsh Check & Proceed reaches Export, or says why not.** The popup that
  stopped Quality is now titled "Quality check did not finish" and names what
  failed and which button to press. A missing Gmsh element report says to run
  Generate mesh again, instead of stopping Quality with no message. One check
  never runs twice at once, and a result for a mesh that has since been
  replaced can no longer move the step on.
- **A meshed step is locked, and can be unlocked.** Once a step has produced
  the mesh on screen, its settings are read-only under a banner that says so,
  and edits from the GUI, the command line or a script are refused; the
  geometry, region seeds and farfield are locked with it. To change it,
  right-click the step in the outline (or use the banner) and choose Unlock
  and discard later results…. The confirmation lists the steps that will be
  reset, the results that are set aside with their size on disk, the snapshot
  the rerun starts from and any exports that go out of date. Exported files
  are never moved or deleted; they are only marked as made from an older
  mesh.
- **Undo an unlock.** Restore previous mesh and settings puts the mesh, the
  settings and the step states back together. It stays available until a new
  run actually starts, so a launch that is refused does not use it up. If
  FoamMesh is closed or crashes half-way through an unlock or an undo, the
  case finishes or rolls it back when it is next opened, before anything can
  run.
- **Each snappy stage is kept.** Base grid, Castellation, Snap and Layers are
  each kept as a verified copy with the case. An edited stage starts from
  the stage before it (Snap from Castellation, Layers from Snap), never from
  its own old output; a missing earlier stage is rebuilt first. Settings >
  Preferences sets how much disk the copies may take (20 GiB by default) and
  how much free space to leave (1 GiB). A copy that does not fit is skipped
  and the step says what that means for a later rerun; a refusal for disk
  space says needed, free and reserve in plain words.
- **A section says what it shows.** When only the outer surfaces of a large
  mesh are loaded, the section panel says so (Boundary-only preview,
  Approximate cap — no cell data, Computing section, Exact section, Cap
  unavailable) instead of passing a hollow shell off as a cut. Surfaces cut
  by a plane are filled only where the cut forms closed loops: holes and
  separate bodies are kept, an open sheet is not filled, and a fill is
  trimmed by the other planes. Raising a plane never loads the whole volume
  by itself; Load full volume is offered, and refused above its limit.
- **Exact sections of large meshes.** Load cells for the cut reads the mesh
  in a background worker and draws only the cells the planes meet, with the
  real cells, not a shell. It works on meshes far past what fits on screen
  as a full volume (about 1 s at 1 M cells, 5–9 s at 8 M on the test
  machine). A new request replaces the one waiting, and the work is
  cancelled when the plane is cleared or deleted, the mesh is remeshed or
  unlocked, or the case is closed. A cut too dense to draw keeps the
  previous section on screen and says what to narrow.
- **Four section modes.** Slice (a flat section with cell outlines), Cut
  cells (every whole cell the plane passes through, on both sides), Clip (a
  smooth half) and Clip by whole cells (a stepped half) share one selector.
  Colour the cut by quality, cell type, refinement level or zone; the colours
  follow the cells they came from, a missing value is named rather than drawn
  as zero, and the scale holds still while the plane moves.
- **Place the plane by number.** Type the offset in the model's unit, step it
  with − and + or PgUp/PgDn (Shift for a tenth) by the cell size across the
  plane, flip which side is kept without moving the plane, and turn it by
  typed angles under Advanced. The keys act only while the view or the
  section panel has the keyboard, so they never steal a number you are
  typing. Look along plane turns the camera flat onto the section and puts it
  back when pressed again.
- **Dragging stays responsive.** On a large mesh a clip follows the mouse as a
  preview labelled "Preview while moving"; a slice or cut keeps its last
  result, labelled "Section at previous position", until the plane is let go.
- **Named sections, compare and freeze.** A section holds up to six named
  planes and is saved with the case by name, to be chosen again from the
  Saved list. Compare cuts the kept copy of each ticked snappy stage with the
  same planes, side by side under one legend, each labelled with its stage; a
  stage that was never kept is listed as unavailable, never replaced with the
  current mesh. Freeze cells keeps the cells of a cut on screen while the
  planes move; after a remesh they are shown from the kept stage, labelled,
  or dropped with the reason — never matched to cells of the new mesh.
- **Grading says where the small cells go.** Each axis of the base grid has a
  Grading ratio (1 or more; the largest cell over the smallest) and Fine
  cells at: − side (start), + side (end), Centre or Both edges. The page says
  what it will write, including the ratio a two-sided grading actually
  reaches, and refuses a grading with too few cells. Custom blocks get the
  same choice, plus Custom profile for typed segments; choosing a side
  rewrites the grading text, which stays editable.
- **The old "Fine end of X is the start" switch did the opposite.** On a
  custom block it put the small cells at the end, not the start, whenever the
  ratio was above 1 (measured on OpenFOAM 13: first cell 0.089, last 0.356
  for ratio 4). A turned-round grading with segments was also written
  unturned. Opening an existing project changes no mesh: every blockMeshDict
  is written exactly as before, and the choice is set to the side the small
  cells really were on. Where the switch was on, the base grid page shows a
  one-time note that the small cells were at the end and still are; choose
  Start to move them.
- **Farfield: box, sphere or cylinder, on both engines.** The outer boundary
  can be a box, a sphere or a cylinder around the model, with an automatic or
  typed centre, a radius, and for a cylinder a length and any axis. One
  setting serves both engines and survives switching between them. On Gmsh
  the bodies are cut out of the shape (a sphere's surface is `far_field`, a
  cylinder's is `far_field_side`, `far_field_inlet` and `far_field_outlet`
  along its axis); on snappy the shape becomes the outer boundary, one patch
  named `far_field`, and the background block grows to hold it. A farfield
  that would not hold the model is refused with a size that would. Measured
  on OpenFOAM 13, the fluid volume came within 0.4 % of the shape minus the
  body on every shape, the tilted cylinder included.
- **Farfield… on the Geometry page.** Beside Add, Farfield… opens the same
  setting: the controls follow the shape as it is chosen, a Farfield (shape)
  row lists it, Remove switches it off, and the view draws it with the patch
  names the chosen engine will give it. On Domain & regions it is drawn as a
  faint skin labelled "Outer boundary (farfield)", apart from the background
  block. A snappy launch refuses a fluid seed outside or on the farfield or
  inside a closed body, and warns when a seed sits in a sealed pocket.
- **Mesh quality and layer controls from OpenFOAM 13.** Min face flatness
  (strict and relaxed) is back on the quality settings, because v13 does use
  it; Max concavity of a merged layer face and Merge layer faces on one cell
  are on the layers page. Each writes nothing until it is set, so existing
  cases write the same dictionaries.
- **Exclude points.** Domain & regions takes points that name spaces to
  remove from the snappy mesh. Each has its own cube handle, drawn with the
  seeds, and the table says what the pre-launch check found. An exclude
  point in the same space as a seed, which OpenFOAM would silently ignore,
  refuses the launch once a finer check confirms it; before that it is a
  warning.
- **Change the core count of a mesh.** On the snappy route, Meshing resources
  offers Change core count of the mesh…. It shows what moves, what is not
  carried over (sets and refinement files) and what goes out of date, and
  runs only when confirmed. The change is made on a copy and checked (cells,
  faces, patches, zones and fields) before it replaces the live case, so a
  failure, a full disk or a crash leaves the old decomposition as it was.
  `foammesh redistribute preview|run` does the same from the command line.
- **See what checkMesh flagged.** Run every topology check, Run every geometry
  check and Write failed sets join Write the problem faces as a surface on
  both engines' check pages; the defaults run checkMesh exactly as before. After a check, Highlights from the last check lists what it
  wrote, one tick each, and draws a ticked result over the mesh: bad points
  as points, bad faces and cells as surfaces, each labelled with its check.
  Anything that cannot be drawn is greyed out with the reason.
- **Choose which feature edges are kept.** The Surface features page can keep
  only the edges inside or outside a box, or on one side of a plane, and can
  add edges from a feature file. It says when a subset kept no edges, and
  changing any of these makes extraction and every mesh after it out of date.
- **Fixes.**
  - A refreshed snappy dictionary no longer grows the background block a
    little more every time.
  - A real OpenFOAM 13 mesh that stores a list of equal values in short form
    now previews instead of being refused.
  - An added feature file is found by OpenFOAM 13 (the dictionary named it
    without its full file name).
  - A sphere or cylinder farfield on Gmsh no longer reports its faces as the
    sides of a box, or a box padding it never used.
  - A locked step's page stays read-only after a job ends or after its own
    run, and a locked region form or exclude-point table says under its
    fields why the edit was refused, instead of doing nothing or showing a
    bare "Operation failed".
  - The farfield is locked with the rest of a published mesh, from the
    Geometry page, the Gmsh panel and the command line alike.
- **Checked live on both engines.** A pass through the real windows walked
  the snappy and Gmsh routes on OpenFOAM 13: rename, removing layers,
  Proceed after an edit, Check & Proceed, unlock and undo, sections, plane
  placement, the new OpenFOAM 13 controls, farfields and changing the core
  count. It found the problems below, which are fixed.
  - A snappy mesh made on several cores can be unlocked and meshed again: the
    rerun starts from the restored stage instead of the old split mesh, and
    each regenerated stage is kept as its own result, not as the stage before
    it.
  - A case meshed on several cores reopens in its workflow, instead of as
    "External mesh" with the outline gone.
  - Adding a row to a table (a refinement, a layer group, a size field) keeps
    the values typed above it on the same page; before, they were dropped and
    never reached the mesher.
  - A layer group added on Boundary layers, or one that picks patches by a
    name pattern, is kept, instead of being deleted a moment after it was
    added.
  - Editing a refinement level no longer marks feature extraction out of
    date, and unlocking a step after deleting a box, sphere or cylinder no
    longer fails.
  - checkMesh highlights work when OpenFOAM runs in WSL; before, every
    highlight was greyed out as if the check could not write it.
  - Change core count of the mesh… works from the window: it used to refuse
    every click, and then its confirmation crashed. A change cut short by a
    crash, or by OpenFOAM being stopped, leaves the old decomposition as it was and
    no longer blocks the next change.
  - A Gmsh farfield's outer faces are published as patches, not walls, so a
    solver no longer treats the farfield as a solid wall. On snappy,
    detecting the fluid region with a farfield puts the seed inside the
    farfield.
  - The Farfield dialog grows to fit when a "Not accepted" line or the
    cylinder rows appear, instead of squashing the fields above them.
  - Rename offers the name the row shows; on an imported STL it offered the
    volume's name, so accepting it renamed the boundary after its volume.
  - After an unlock the view labels the mesh it keeps: "Previous mesh — edits
    to <step> not applied · revision N". A finished stage run says which
    revision it published.
- **Known limits.**
  - Keeping or refusing sealed cavities is a Gmsh setting only; on snappy a
    cavity is kept only if a region seed is placed in it, and a seed there is
    a warning.
  - On Gmsh a farfield needs CAD (STEP or IGES). With an STL model the
    Farfield dialog says why and keeps the setting, and the run meshes
    without a farfield and says so on the Quality page. On snappy the
    farfield is one patch, `far_field`, on every shape; it is not split into
    side, inlet and outlet.
  - There is no fixed limit on the number of cells. Loading, sections and
    meshing are refused only when the free memory cannot hold them, and the
    message says how much they need. Sections of 20 M cells take about
    4–5 s (a two-plane clip about 5.2 s); 50 M cells took 12–44 s using
    12–15 GB. Meshing runs inside WSL, whose own memory limit (about half the
    machine's RAM by default) is not yet counted.
  - The view uses the GPU that Windows gives it, of any make. If a faster
    GPU sits idle, the render note names it and says how to switch in
    Windows Settings › Graphics. While you rotate a large mesh a lighter copy
    is drawn, with full detail when you let go.
  - Dragging a section plane shows the plane moving; the exact cut is drawn
    when you let go, which still takes up to about half a second on a 5 M-cell
    volume.
  - On snappy, changing min face flatness or any other mesh quality limit
    on the Quality page re-runs the mesh from Snap, because snappyHexMesh
    uses these limits while it snaps and adds layers. The page says so
    before you edit. On Gmsh a change re-runs only the quality check.
  - A snappy mesh split into more separate regions than you placed seeds
    (for example by an exclude point in the wrong pocket) is now marked not
    ready to run, with the region count. This was checked against a real
    run's log but not yet in a live run.
  - FoamMesh closed unexpectedly once while a Gmsh mesh was run again with a
    section plane and a checkMesh highlight both on screen. It has not
    happened again in five attempts to repeat it.
  - The faster drag, the immediate "Unlocking…" and "Cancelling…" feedback
    and the cancelled Gmsh run keeping its mesh on screen were checked by
    tests but not yet timed in a live run.
  - Stage copies, Compare and a replayed rerun are snappy only; Gmsh meshes in
    one pass and reruns from its settings. Unlock keeps one undo.
  - A project meshed before this release has no publication record, so its
    steps stay unlocked until they are meshed again.
  - Change core count needs an already decomposed case on the snappy route;
    one-rank cases, the collated file format and multi-region meshes are
    refused with the reason.
  - The subset box and plane for feature edges are typed in; there is no
    handle in the view for them.

### Large models, parallel runs and resuming a run

- **Large far fields mesh quickly.** On snappy, a far field around small
  bodies is meshed coarse and refined back to the cell size you asked for
  around the bodies, so every size on the bodies is unchanged. A 0.5 m
  quadcopter in the default far field at 20 mm started from about 43,000
  background cells instead of 5.9 million, where castellation used to run for
  50 minutes and then fail.
- **See the cost before you run.** The base grid and Castellation pages show
  how many cells castellation starts from and how much memory they take, and
  warn when that will not fit in free memory. Settings > Preferences has a
  Stage time limit (0 means no limit); a stage stopped by it names the
  setting.
- **Auto uses the machine.** With the core count on Auto, snappy meshes on the
  WSL host's physical cores less one, limited only by free memory; before, it
  ran on one core. The Meshing resources page shows the count and how Auto
  reached it ("Auto: 16 physical cores on the WSL host, less 1; 64 GiB
  free"). Snap and Layers use the count Castellation ran on. Gmsh threads
  follow the same rule, and the old 64-thread cap is gone. More ranks than
  physical cores are started with `--oversubscribe` instead of failing.
- **A stopped Run to end can be resumed.** Stopping or losing a Run to end
  keeps every stage it finished, and Resume starts from the next one. A stage
  run on several cores is gathered and kept as soon as it ends. Save's
  tooltip says that finished stages are kept while a run is going.
- **A run meshes what is on the page.** A stage run uses the values typed on
  its page even before they are saved, and the base grid estimate follows
  geometry that is added, hidden or removed.
- **Importing big or messy models.** An OBJ whose faces each carry their own
  points is read as one shell, not one shell per triangle. The shell and
  self-intersection checks are much faster on large models. An import that
  runs out of memory fails with a message instead of hanging. The import
  dialog and the Geometry page say how big the whole model is.
- **Scale and the base grid.** Scale converts vertices you typed by hand, and
  the background block always surrounds the geometry, whatever scale an older
  project saved. Every base grid field states its unit and what it does;
  Standoff is a ratio; in target-size mode Castellation's base cell size is
  the target cell. Each refinement level says the cell size it makes, beside
  the field and in the table. Every visible axis of the domain box says its
  span.
- **Regions and features.** Accept all replaces the regions found before
  rather than adding to them, and Add starts a new seed inside the fluid.
  FoamMesh warns when the outside is meshed on a box flush with the model, on
  both sides of a surface, or around a duct. Solids with different feature
  levels each get their own feature file, the extracted-edges table lists
  feature pieces apart from their surface, and Castellation says which
  surfaces are written unrefined at feature level 0. OpenFOAM 13 has no
  separate curvature refinement; the help for the feature angle says how to
  get the same effect.
- **Fixes.**
  - Removing a geometry takes it out of the case completely: out of the
    readiness checks and the next prepared model, and its files are cleaned
    up when the case is next opened. A geometry removed but never saved comes
    back when the case is reopened, as the saved case still uses it.
  - A rerun after an unlock meshes the restored mesh, not an old split copy
    left from a parallel run.
  - An emptied layer group is kept; Remove on the older castellation page
    takes effect at once; an edit refused on a locked step says why; Delete
    removes the selected rows.
  - Kept stage copies that a newer copy replaces are pruned.
  - A patch list written without its count is read.
  - Settings rows sit one spacing apart, and hidden rows leave no gap.
- **Known limits.**
  - The parallel resume and the processor-folder fix were checked by tests
    and on a stand-in host, not yet in a live run on every machine size.
  - Restoring unsaved edits after a crash does not yet tidy geometry those
    edits had removed; it is tidied when the case is next opened.

## Plan 22 — Gmsh replaces the SALOME pipeline — 2026-07-31

- **The SALOME hybrid pipeline is gone.** Its code, tests, scripts, schema
  section have been removed, along with the 23.4 GB `FoamMeshSalome915` WSL
  distribution.
  Measured against the same fifteen geometries, SALOME meshed twelve and only
  two of those passed `checkMesh`, at roughly sixty seconds a case.
- **Gmsh 4.15.2 is the second pipeline**, running in the existing
  `OpenFOAM13Runtime` WSL distribution alongside OpenFOAM Foundation 13. Its
  runtime is an 89 MB shared library. It meshes all fifteen geometries, all
  fifteen pass `checkMesh`, median maximum non-orthogonality is 50.1 against
  SALOME's 50.4, and the mean wall clock is 3.75 s a case.
- **Configuration version 13 → 14.** Projects saved on version 13 cannot be
  opened; the error names the version and the reason rather than saying only
  that the version is unsupported. FoamMesh has had no release, so no saved
  project is affected.
- **Boundary layers apply to every boundary surface.** Gmsh grows real 3D prism
  layers off imported CAD, but cannot restrict them to a chosen subset of
  patches. Per-patch layer selection remains a Snappy capability. The control
  says so rather than offering a scope Gmsh would ignore.
- MED import and the MED-based canonical entry point are removed with the
  SALOME pipeline.
- This is a new-build schema. FoamMesh does not include old-project migration,
  compatibility readers, legacy writers, or retired product runtimes.

## Plan 20 dual-pipeline build — 2026-07-30

- New cases begin with no meshing method selected. Choosing a meshing method
  mounts only that engine's workflow and preserves the inactive engine's
  settings without exposing its task pages.
- All OpenFOAM execution targets OpenFOAM Foundation 13 in the qualified
  `OpenFOAM13Runtime` WSL distribution. Native-PATH, OpenCFD, bundled-solver,
  and mixed-profile execution are disabled.
- Surface, volume, layer, zone, and interface editors use stable prepared
  geometry IDs and drive viewport highlighting. Interface selection
  highlights both master and slave faces.
- Live retained references cover Snappy serial/2-rank/4-rank meshes. Published
  meshes pass Foundation-v13 `checkMesh`.

## Unreleased — UIX overhaul (plan phases U1–U7)

### Highlights

- **Deterministic automation journeys**: geometry diagnostics, full authored
  meshing, separately confirmed QA adjustment, recovery-backed transform,
  staged converter import, and export/save/archive use exact parameter-bound
  facade plans across in-process and REST transports.
- **Fail-closed release evidence**: live OpenFOAM, GUI/visual/accessibility,
  packaged desktop/headless, clean-checkout, and reproducibility
  matrices produce one checksummed candidate record. Missing host evidence can
  no longer be represented by an unconditional test skip.

- **Main-window-first shell**: nine-menu structure (File · Edit · Mesh ·
  Case Tools · View · Parallel · Settings · External Tools · Help) with a
  central action policy — no dead actions; disabled actions state why.
- **Case lifecycle**: sidecar metadata with mesh fingerprints, workflow/
  mesh-origin provenance, locking, atomic saves, and an auditable unified
  transaction history (state edits + artifact events).
- **Mesh operations**: structured Mesh Info (topology, bounds, zones,
  file metadata, report export); Foundation-v13 transforms with bounding-box
  preview and automatic rollback; Mesh Check dashboard with streamed output,
  fingerprint-keyed staleness, and failed-set highlighting; staged surface
  and post-mesh repair; **Restore Previous Mesh**.
- **Import/export matrix**: seven capability-gated mesh converters with
  staged, checksummed, recoverable imports; copy-vs-replace native import;
  unified export dialog (native case, VTU with read-back validation,
  Gmsh/CGNS experimental, Fluent via `foamMeshToFluent`, in-place
  ASCII/binary conversion via `foamFormatConvert` with controlDict
  preserve/restore); completion dialogs with path/size/warnings/Open Folder.
- **Jobs**: bounded-output streaming job manager with process-tree cancel and
  a compact status-bar progress surface (name, elapsed, Cancel, Show Log).
- **Headless parity**: the CLI (`info`, `check`, `transform`, `restore`,
  `import-mesh`, `export`, `formats`, `history`) and REST API case routes
  call the exact services the GUI uses.
- **Accessibility**: text verdicts (never colour alone), safe default buttons
  on destructive confirms, screen-reader names for icon-only controls.

### New-build schema policy

- FoamMesh accepts only the current project and configuration schema.
- Older or future schema versions are rejected explicitly; there is no
  compatibility reader, conversion command, or silent value translation.
- The authored Export step records into the same export history as
  Case Tools → Export.

### Known gaps in this build

- The live Foundation-v13 converter/export matrix (real utilities on the
  validation machine) is pending.
- Gmsh and CGNS export remain **experimental** until live round-trip
  fixtures pass.
- Tutorials are shipped with the local FoamMesh documentation set.
