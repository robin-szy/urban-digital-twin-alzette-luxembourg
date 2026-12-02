# Spec Delta

## ADDED Requirements

### Requirement: Consumers take a dataset's variant key from its binding

Code that filters, counts or displays a dataset's rows by area SHALL obtain the variant key from that dataset's binding, not from a literal key. Changing a dataset's binding SHALL change every such filter, count and map layer for that dataset without further edits.

#### Scenario: Rebinding the building population

- **WHEN** `building_population` is rebound from the 500 m corridor to `watersheds`
- **THEN** the building count shown with flood costs, the published layer filters and the map framing all use `watersheds` without any code change outside the registry

#### Scenario: No literal key left

- **WHEN** the code base is searched for a literal variant key used to filter or display a bound dataset
- **THEN** none is found, except a key that a client uses as its own declared binding

### Requirement: A variant a client depends on is kept built through a binding

A variant that a map client reads directly SHALL be bound to a dataset of its own in the registry, so it is built for every reach even when no computing module is bound to it.

#### Scenario: Water clip after the corridor is unbound

- **WHEN** no computing dataset is bound to the 500 m corridor any more and a new reach is selected
- **THEN** the 500 m corridor is still built for that reach, because the water clip is bound to it, and the water surface is clipped as before

### Requirement: Building-level datasets share one area

Datasets assessed per building or published as building-level layers — 3D buildings, building population, official flood zones as shown, land cover, addresses and the published terrain — SHALL be bound to the same variant, so that every building with a result has a 3D footprint to click and the counts describe the same area. Flood-damage figures MAY use a narrower flood-extent variant, since damage can only occur where water can reach.

#### Scenario: Building with a population result

- **WHEN** a building has a population value for the current reach
- **THEN** it is also present among the 3D buildings for that reach

#### Scenario: Flood costs on the flood extent

- **WHEN** flood costs are computed for a reach
- **THEN** the assessed buildings are those intersecting the bound flood extent, and the result reports that variant as its domain
