# Spec Delta

## MODIFIED Requirements

### Requirement: The served area of interest is displayable

The AOI variants for the selected reach SHALL be available as map layers, so a user can see the area their data is being clipped to rather than inferring it. The area of interest shown by default SHALL be the variant the building-level datasets are bound to (the watersheds), together with the reach centerline.

#### Scenario: Viewing the area of interest

- **WHEN** a reach has been built
- **THEN** its AOI variants are available as layers in the map client, and the watersheds polygon is the one shown by default instead of the 500 m corridor

#### Scenario: Reach centerline is viewable

- **WHEN** a user displays the selected reach
- **THEN** the validated centerline is available alongside the AOI polygons

## ADDED Requirements

### Requirement: Tributaries of the reach are shown with the centerline

Whenever the reach centerline is shown, the officially recorded watercourses (the national river-kilometre dataset) whose mouth lies on the reach SHALL be available as a map layer drawn in baby blue, each over its full recorded length, also where it runs beyond the watersheds. The tributaries' own catchments are not shown and do not change any dataset's area. The reach's own river SHALL NOT be drawn in that layer.

#### Scenario: Tributaries with the centerline

- **WHEN** the "Area of interest" layers of the current reach are shown
- **THEN** a tributaries layer is listed next to the centerline, styled baby blue, containing every official watercourse whose mouth is on the reach, each drawn in full

#### Scenario: Unrecorded fragments are not shown

- **WHEN** a short unnamed stream lies inside the watersheds but is not in the official river-kilometre dataset (e.g. drainage near the airport)
- **THEN** it does not appear in the tributaries layer

#### Scenario: Stream joining elsewhere

- **WHEN** an official watercourse lies partly inside the watersheds but its mouth is not on the reach
- **THEN** it does not appear in the tributaries layer

#### Scenario: River itself excluded

- **WHEN** the tributaries layer is drawn
- **THEN** no part of the reach's own river appears in it

#### Scenario: Reach switch

- **WHEN** another reach becomes current
- **THEN** the tributaries layer shows the watercourses joining the new reach, not the previous one's
