# Spec Delta

## ADDED Requirements

### Requirement: Watersheds follow the main stem of the reach's river

Where a watershed source layer records, for each sub-catchment, the sub-catchment its water flows into next and the cumulative upstream area draining through it, the watershed variant SHALL select only sub-catchments on the main stem of the reach's river. The main stem SHALL be determined from the source's own downstream links: starting from the most downstream sub-catchment the reach runs through, the next upstream main-stem sub-catchment is, among those flowing into it, the one with the largest cumulative upstream area. The variant SHALL keep the main-stem sub-catchments the reach runs through, each whole, and dissolve them into one polygon.

#### Scenario: Tributary sub-catchment grazed at a confluence

- **WHEN** the reach centerline crosses a few metres into a tributary's sub-catchment where the tributary joins the river
- **THEN** that sub-catchment is not included, because it is not on the main stem

#### Scenario: Reach ends inside a sub-catchment

- **WHEN** a reach starts or ends partway through a main-stem sub-catchment
- **THEN** that sub-catchment is included whole, not cut at the reach end

#### Scenario: Tributaries further upstream

- **WHEN** a reach runs along the river past several confluences
- **THEN** none of the tributaries' sub-catchments are included, only the river's own sub-catchments along the reach

#### Scenario: Cumulative area is not taken as polygon area

- **WHEN** the source's cumulative upstream area field is read
- **THEN** it is used only to choose the main branch at a confluence, never as the area of the selected polygon

#### Scenario: Bank drained by a tributary near the river

- **WHEN** the land on one bank of the reach belongs to a tributary's sub-catchment (at a confluence, or where a tributary runs alongside the river before joining)
- **THEN** that bank is still in the area up to the configured band width (500 m) from the reach centerline, because the band along the river is added to the main-stem sub-catchments

#### Scenario: Nothing beyond the band is added from tributaries

- **WHEN** a tributary's sub-catchment extends kilometres away from the river
- **THEN** only its part within the band is in the area, and none of the tributary's sub-catchments is taken whole

#### Scenario: Band stops at the reach ends

- **WHEN** the band is added
- **THEN** it ends flat at the reach's first and last kilometre, like the corridor, and does not extend past them along the river

#### Scenario: Band width is part of the area's identity

- **WHEN** the band width changes
- **THEN** the area has a different variant key and is built anew, never served from an entry built with another width

#### Scenario: Source lacks the network fields

- **WHEN** the configured source layer has no downstream link or cumulative area field
- **THEN** the variant reports itself unavailable with the missing fields named, and its declared fallback applies

### Requirement: Gauge-section watersheds remain available as their own variant

The gauge-to-gauge watershed sections SHALL remain available as a separate variant, `watersheds_gauged`, with its own configured source, taking whole sections the reach runs through as before. Introducing the main-stem `watersheds` variant SHALL NOT change the area of any dataset bound to `watersheds_gauged`.

#### Scenario: Precipitation area unchanged

- **WHEN** a dataset bound to `watersheds_gauged` is resolved for a reach after this change
- **THEN** its area equals what the previous `watersheds` variant produced for that reach from the same source

#### Scenario: Both variants listed

- **WHEN** the available variants are listed
- **THEN** `watersheds` and `watersheds_gauged` are both reported, each with its own availability and reason
