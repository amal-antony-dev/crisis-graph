//! Flood areas as a water surface, and boat missions across it (M11).
//!
//! In a road graph, water exists only where a road is flooded. In a regional
//! flood that is not enough: boats cross the fields between the roads, and a
//! victim is usually many flooded roads away from any dry road (the first
//! dry run of the synthetic 2018 flood, `docs/event-data-engineering.md`
//! Stage 5). A **flood area** is a polygon of the water surface, applied by
//! a verifier (T7a). Its only use is here: to say where a boat can go.
//! Segment hazards stay the only authority for roads and route verification.
//!
//! The water map is a grid over the dataset's junctions (50 m cells in a
//! local metric projection): the union of the active areas, rasterised by
//! scanline fill, cut into water bodies (8-connected), and for each junction
//! whether it is in water or on the shore of one (a dry junction within
//! 60 m of a wet cell). Planning is a grid search (Dijkstra, 8-connected)
//! over one water body. Everything here is pure: no I/O.
//!
//! The water legs it produces are **estimates**, never verified: there is no
//! information on current, depth or obstacles. They are stored and shown as
//! such, as in M6b.

use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, VecDeque};
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Side of a grid cell, metres.
pub const WATER_CELL_M: f64 = 50.0;
/// A dry junction this close to a wet cell is on that water's shore, metres.
pub const SHORE_M: f64 = 60.0;
/// Furthest the crew walks from the water to victims on a dry pocket, metres.
pub const MAX_WALK_M: f64 = 500.0;
/// Walking (or wading, carrying) speed on the foot leg.
pub const WALK_SPEED_KMH: f64 = 3.0;
/// Margin around the junctions' bounding box covered by the grid, metres.
pub const GRID_MARGIN_M: f64 = 1_000.0;
/// Most vertices in one flood area (T7a validation).
pub const MAX_AREA_VERTICES: usize = 200_000;
/// Most cells in the grid: a guard against a dataset far larger than a pilot.
pub const MAX_GRID_CELLS: usize = 4_000_000;

/// A polygon: the outer ring, then any holes. Positions are `[lon, lat]`.
pub type Polygon = Vec<Vec<[f64; 2]>>;

#[derive(Debug, thiserror::Error, PartialEq)]
pub enum AreaGeometryError {
    #[error("geometry must be a GeoJSON Polygon or MultiPolygon, not {0}")]
    Type(String),
    #[error("malformed coordinates: {0}")]
    Malformed(String),
    #[error("ring {0} has fewer than 4 positions or is not closed")]
    Ring(usize),
    #[error("position out of range: {0}")]
    Range(String),
    #[error("{0} vertices, more than the limit of {1}")]
    TooManyVertices(usize, usize),
    #[error("geometry has no polygon")]
    Empty,
}

/// Parse and validate a GeoJSON `Polygon` or `MultiPolygon` geometry (WGS84):
/// closed rings of at least four positions, longitudes and latitudes in
/// range, at most [`MAX_AREA_VERTICES`] vertices.
pub fn parse_area_geometry(geometry: &Value) -> Result<Vec<Polygon>, AreaGeometryError> {
    let kind = geometry.get("type").and_then(Value::as_str).unwrap_or("nothing");
    let coordinates = geometry
        .get("coordinates")
        .and_then(Value::as_array)
        .ok_or_else(|| AreaGeometryError::Malformed("no coordinates array".into()))?;
    let polygons: Vec<&Value> = match kind {
        "Polygon" => vec![geometry.get("coordinates").expect("checked above")],
        "MultiPolygon" => coordinates.iter().collect(),
        other => return Err(AreaGeometryError::Type(other.to_string())),
    };
    let mut parsed = Vec::with_capacity(polygons.len());
    let mut vertices = 0usize;
    let mut ring_index = 0usize;
    for polygon in polygons {
        let rings = polygon.as_array().ok_or_else(|| AreaGeometryError::Malformed("polygon is not an array".into()))?;
        if rings.is_empty() {
            return Err(AreaGeometryError::Malformed("polygon without rings".into()));
        }
        let mut out = Vec::with_capacity(rings.len());
        for ring in rings {
            let positions = ring.as_array().ok_or_else(|| AreaGeometryError::Malformed("ring is not an array".into()))?;
            let mut points = Vec::with_capacity(positions.len());
            for position in positions {
                let pair = position.as_array().filter(|p| p.len() >= 2);
                let lon = pair.and_then(|p| p[0].as_f64());
                let lat = pair.and_then(|p| p[1].as_f64());
                let (Some(lon), Some(lat)) = (lon, lat) else {
                    return Err(AreaGeometryError::Malformed("position is not [lon, lat]".into()));
                };
                if !(lon.is_finite() && lat.is_finite() && (-180.0..=180.0).contains(&lon) && (-90.0..=90.0).contains(&lat)) {
                    return Err(AreaGeometryError::Range(format!("[{lon}, {lat}]")));
                }
                points.push([lon, lat]);
            }
            if points.len() < 4 || points.first() != points.last() {
                return Err(AreaGeometryError::Ring(ring_index));
            }
            vertices += points.len();
            if vertices > MAX_AREA_VERTICES {
                return Err(AreaGeometryError::TooManyVertices(vertices, MAX_AREA_VERTICES));
            }
            ring_index += 1;
            out.push(points);
        }
        parsed.push(out);
    }
    if parsed.is_empty() {
        return Err(AreaGeometryError::Empty);
    }
    Ok(parsed)
}

/// `[min_lon, min_lat, max_lon, max_lat]` of the polygons' outer rings.
pub fn bounds(polygons: &[Polygon]) -> Option<[f64; 4]> {
    let mut points = polygons.iter().filter_map(|p| p.first()).flatten().peekable();
    points.peek()?;
    Some(points.fold([f64::MAX, f64::MAX, f64::MIN, f64::MIN], |b, p| {
        [b[0].min(p[0]), b[1].min(p[1]), b[2].max(p[0]), b[3].max(p[1])]
    }))
}

/// Local equirectangular projection (metres) around a centre. Over a pilot
/// area of tens of kilometres its error is far below one grid cell.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Projection {
    lon0: f64,
    lat0: f64,
    m_per_deg_lon: f64,
    m_per_deg_lat: f64,
}

impl Projection {
    pub fn new(lon0: f64, lat0: f64) -> Self {
        let lat = lat0.to_radians();
        Self {
            lon0,
            lat0,
            m_per_deg_lat: 111_132.92 - 559.82 * (2.0 * lat).cos() + 1.175 * (4.0 * lat).cos(),
            m_per_deg_lon: 111_412.84 * lat.cos() - 93.5 * (3.0 * lat).cos(),
        }
    }

    pub fn to_xy(&self, p: [f64; 2]) -> (f64, f64) {
        ((p[0] - self.lon0) * self.m_per_deg_lon, (p[1] - self.lat0) * self.m_per_deg_lat)
    }

    pub fn to_lonlat(&self, x: f64, y: f64) -> [f64; 2] {
        [self.lon0 + x / self.m_per_deg_lon, self.lat0 + y / self.m_per_deg_lat]
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
struct Grid {
    x0: f64,
    y0: f64,
    cell: f64,
    cols: usize,
    rows: usize,
}

impl Grid {
    fn len(&self) -> usize {
        self.cols * self.rows
    }

    fn cell_of(&self, x: f64, y: f64) -> Option<usize> {
        let c = ((x - self.x0) / self.cell).floor();
        let r = ((y - self.y0) / self.cell).floor();
        (c >= 0.0 && r >= 0.0 && (c as usize) < self.cols && (r as usize) < self.rows)
            .then(|| r as usize * self.cols + c as usize)
    }

    fn rc(&self, index: usize) -> (usize, usize) {
        (index / self.cols, index % self.cols)
    }

    fn centre(&self, index: usize) -> (f64, f64) {
        let (r, c) = self.rc(index);
        (self.x0 + (c as f64 + 0.5) * self.cell, self.y0 + (r as f64 + 0.5) * self.cell)
    }

    /// Distance from a point to the nearest point of a cell (0 inside it).
    fn distance_to_cell(&self, x: f64, y: f64, index: usize) -> f64 {
        let (cx, cy) = self.centre(index);
        let half = self.cell / 2.0;
        let dx = ((x - cx).abs() - half).max(0.0);
        let dy = ((y - cy).abs() - half).max(0.0);
        dx.hypot(dy)
    }

    /// Cells within `radius` metres of a point (by distance to the cell).
    fn cells_near(&self, x: f64, y: f64, radius: f64) -> Vec<usize> {
        let reach = (radius / self.cell).ceil() as i64 + 1;
        let c0 = ((x - self.x0) / self.cell).floor() as i64;
        let r0 = ((y - self.y0) / self.cell).floor() as i64;
        let mut cells = Vec::new();
        for r in (r0 - reach).max(0)..=(r0 + reach).min(self.rows as i64 - 1) {
            for c in (c0 - reach).max(0)..=(c0 + reach).min(self.cols as i64 - 1) {
                let index = r as usize * self.cols + c as usize;
                if self.distance_to_cell(x, y, index) <= radius {
                    cells.push(index);
                }
            }
        }
        cells
    }

    /// The 8 neighbours of a cell, with the step length in cells.
    fn neighbours(&self, index: usize) -> impl Iterator<Item = (usize, f64)> + '_ {
        let (r, c) = self.rc(index);
        const STEPS: [(i64, i64); 8] = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)];
        STEPS.iter().filter_map(move |(dr, dc)| {
            let (nr, nc) = (r as i64 + dr, c as i64 + dc);
            if nr < 0 || nc < 0 || nr >= self.rows as i64 || nc >= self.cols as i64 {
                return None;
            }
            let step = if *dr != 0 && *dc != 0 { std::f64::consts::SQRT_2 } else { 1.0 };
            Some((nr as usize * self.cols + nc as usize, step))
        })
    }
}

#[derive(Debug, thiserror::Error, PartialEq)]
pub enum WaterMapError {
    #[error("no junction positions")]
    NoJunctions,
    #[error("grid of {0} cells is larger than the limit of {1}")]
    GridTooLarge(usize, usize),
}

/// Junction positions and the grid over them. Static: built once with the
/// baseline and shared by every water map.
#[derive(Debug)]
pub struct JunctionPositions {
    projection: Projection,
    grid: Grid,
    xy: HashMap<String, (f64, f64)>,
}

impl JunctionPositions {
    /// From `(junction_id, lon, lat)`. The grid covers the junctions'
    /// bounding box plus [`GRID_MARGIN_M`], in cells of `cell_m`.
    pub fn new(points: impl IntoIterator<Item = (String, f64, f64)>, cell_m: f64) -> Result<Self, WaterMapError> {
        let points: Vec<(String, f64, f64)> =
            points.into_iter().filter(|(_, lon, lat)| lon.is_finite() && lat.is_finite()).collect();
        if points.is_empty() {
            return Err(WaterMapError::NoJunctions);
        }
        let (mut min_lon, mut min_lat, mut max_lon, mut max_lat) = (f64::MAX, f64::MAX, f64::MIN, f64::MIN);
        for (_, lon, lat) in &points {
            min_lon = min_lon.min(*lon);
            max_lon = max_lon.max(*lon);
            min_lat = min_lat.min(*lat);
            max_lat = max_lat.max(*lat);
        }
        let projection = Projection::new((min_lon + max_lon) / 2.0, (min_lat + max_lat) / 2.0);
        let (x_min, y_min) = projection.to_xy([min_lon, min_lat]);
        let (x_max, y_max) = projection.to_xy([max_lon, max_lat]);
        let cols = (((x_max - x_min) + 2.0 * GRID_MARGIN_M) / cell_m).ceil() as usize + 1;
        let rows = (((y_max - y_min) + 2.0 * GRID_MARGIN_M) / cell_m).ceil() as usize + 1;
        if cols.saturating_mul(rows) > MAX_GRID_CELLS {
            return Err(WaterMapError::GridTooLarge(cols.saturating_mul(rows), MAX_GRID_CELLS));
        }
        let grid = Grid { x0: x_min - GRID_MARGIN_M, y0: y_min - GRID_MARGIN_M, cell: cell_m, cols, rows };
        let xy = points.into_iter().map(|(id, lon, lat)| (id, projection.to_xy([lon, lat]))).collect();
        Ok(Self { projection, grid, xy })
    }

    pub fn projection(&self) -> Projection {
        self.projection
    }

    pub fn len(&self) -> usize {
        self.xy.len()
    }

    pub fn is_empty(&self) -> bool {
        self.xy.is_empty()
    }

    pub fn lonlat(&self, junction: &str) -> Option<[f64; 2]> {
        self.xy.get(junction).map(|(x, y)| self.projection.to_lonlat(*x, *y))
    }
}

/// Where a junction is with respect to the water.
#[derive(Debug, Clone, PartialEq)]
pub enum JunctionWater {
    /// In a wet cell.
    InWater { cell: usize },
    /// Dry, within [`SHORE_M`] of these wet cells (possibly of several bodies).
    Shore { cells: Vec<usize> },
}

/// Counts for logs and metrics.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct WaterStats {
    pub cells: usize,
    pub wet_cells: usize,
    pub bodies: u32,
    pub junctions_in_water: usize,
    pub junctions_on_shore: usize,
}

/// The water surface of the active flood areas on the grid.
#[derive(Debug)]
pub struct WaterMap {
    positions: Arc<JunctionPositions>,
    /// Water body of each cell; 0 is dry.
    body: Vec<u32>,
    stats: WaterStats,
    /// Only junctions in or near water.
    junctions: HashMap<String, JunctionWater>,
}

impl WaterMap {
    /// Rasterise the union of `areas` (each a list of polygons), label the
    /// water bodies and classify the junctions.
    pub fn build(positions: Arc<JunctionPositions>, areas: &[Vec<Polygon>]) -> Self {
        let grid = positions.grid;
        let mut wet = vec![false; grid.len()];
        for polygon in areas.iter().flatten() {
            fill_polygon(&grid, &positions.projection, polygon, &mut wet);
        }
        let (body, bodies) = label_bodies(&grid, &wet);
        let mut junctions = HashMap::new();
        let (mut in_water, mut on_shore) = (0, 0);
        for (id, (x, y)) in &positions.xy {
            let Some(cell) = grid.cell_of(*x, *y) else { continue };
            if body[cell] != 0 {
                in_water += 1;
                junctions.insert(id.clone(), JunctionWater::InWater { cell });
                continue;
            }
            let cells: Vec<usize> = grid.cells_near(*x, *y, SHORE_M).into_iter().filter(|c| body[*c] != 0).collect();
            if !cells.is_empty() {
                on_shore += 1;
                junctions.insert(id.clone(), JunctionWater::Shore { cells });
            }
        }
        let stats = WaterStats {
            cells: grid.len(),
            wet_cells: wet.iter().filter(|w| **w).count(),
            bodies,
            junctions_in_water: in_water,
            junctions_on_shore: on_shore,
        };
        Self { positions, body, stats, junctions }
    }

    pub fn stats(&self) -> WaterStats {
        self.stats
    }

    /// Whether any water is mapped (no active flood area means none).
    pub fn has_water(&self) -> bool {
        self.stats.wet_cells > 0
    }

    pub fn junction(&self, id: &str) -> Option<&JunctionWater> {
        self.junctions.get(id)
    }

    pub fn in_water(&self, id: &str) -> bool {
        matches!(self.junctions.get(id), Some(JunctionWater::InWater { .. }))
    }

    pub fn on_shore(&self, id: &str) -> bool {
        matches!(self.junctions.get(id), Some(JunctionWater::Shore { .. }))
    }

    /// Water bodies a junction is in or on the shore of.
    pub fn bodies_of(&self, id: &str) -> Vec<u32> {
        let mut bodies: Vec<u32> = match self.junctions.get(id) {
            Some(JunctionWater::InWater { cell }) => vec![self.body[*cell]],
            Some(JunctionWater::Shore { cells }) => cells.iter().map(|c| self.body[*c]).collect(),
            None => Vec::new(),
        };
        bodies.sort_unstable();
        bodies.dedup();
        bodies
    }

    /// Plan a boat trip from the victims at `victim` to a staging point.
    ///
    /// `staging_road_s` holds the candidate staging junctions (dry junctions
    /// the road leg's vehicle can reach from a depot) with the road time from
    /// each to the nearest shelter with beds. The staging point minimises
    /// walking + water + road time; ties go to the shorter road time, then
    /// the junction id, so the choice is deterministic.
    pub fn plan(
        &self,
        victim: &str,
        staging_road_s: &HashMap<String, f64>,
        boat_speed_kmh: f64,
    ) -> Result<AreaPlan, AreaPlanError> {
        let grid = &self.positions.grid;
        let &(vx, vy) = self.positions.xy.get(victim).ok_or_else(|| AreaPlanError::UnknownJunction(victim.to_string()))?;
        let boat_mps = boat_speed_kmh / 3.6;
        let walk_mps = WALK_SPEED_KMH / 3.6;
        let (topology, sources) = match self.junctions.get(victim) {
            Some(JunctionWater::InWater { cell }) => (AreaTopology::Terminal, vec![(*cell, 0.0)]),
            _ => {
                let sources: Vec<(usize, f64)> = grid
                    .cells_near(vx, vy, MAX_WALK_M)
                    .into_iter()
                    .filter(|c| self.body[*c] != 0)
                    .map(|c| (c, grid.distance_to_cell(vx, vy, c) / walk_mps))
                    .collect();
                if sources.is_empty() {
                    return Err(AreaPlanError::NotNearWater(MAX_WALK_M));
                }
                (AreaTopology::Island, sources)
            }
        };
        let field = self.search(&sources, boat_mps);

        let mut best: Option<(f64, f64, &str, usize)> = None;
        for (junction, road_s) in staging_road_s {
            if junction == victim || !road_s.is_finite() {
                continue;
            }
            let Some((cost, cell)) = self.shore_cost(&field, junction) else { continue };
            let candidate = (cost + road_s, *road_s, junction.as_str(), cell);
            let better = match &best {
                None => true,
                Some(b) => match candidate.0.total_cmp(&b.0) {
                    Ordering::Less => true,
                    Ordering::Greater => false,
                    Ordering::Equal => (candidate.1, candidate.2) < (b.1, b.2),
                },
            };
            if better {
                best = Some(candidate);
            }
        }
        let (_, road_s, staging, cell) = best.ok_or(AreaPlanError::NoStaging)?;

        let cells = field.path_to(cell);
        let landing = *cells.first().expect("a path has its source");
        let walk_s = if topology == AreaTopology::Island { sources.iter().find(|s| s.0 == landing).map_or(0.0, |s| s.1) } else { 0.0 };
        let water_s = field.cost[cell] - walk_s;
        let mut points = vec![(vx, vy)];
        points.extend(cells.iter().map(|c| grid.centre(*c)));
        points.push(self.positions.xy[staging]);
        let landing_point = if topology == AreaTopology::Island { Some(self.lonlat(grid.centre(landing))) } else { None };
        Ok(AreaPlan {
            topology,
            victim_junction: victim.to_string(),
            staging_junction: staging.to_string(),
            landing_point,
            walk_m: walk_s * walk_mps,
            walk_s,
            water_m: water_s * boat_mps,
            water_s,
            road_s,
            path: simplify(&points).into_iter().map(|p| self.lonlat(p)).collect(),
        })
    }

    /// Water search from a boat's position (in water, or on a shore), for
    /// [`WaterField::time_to`]. `None` if the boat is not at the water.
    pub fn boat_field(&self, boat: &str, boat_speed_kmh: f64) -> Option<WaterField> {
        let sources: Vec<(usize, f64)> = match self.junctions.get(boat)? {
            JunctionWater::InWater { cell } => vec![(*cell, 0.0)],
            JunctionWater::Shore { cells } => cells.iter().map(|c| (*c, 0.0)).collect(),
        };
        Some(self.search(&sources, boat_speed_kmh / 3.6))
    }

    /// Water time from a [`WaterField`] to a junction on the shore (or in
    /// the water), seconds.
    pub fn time_to(&self, field: &WaterField, junction: &str) -> Option<f64> {
        match self.junctions.get(junction)? {
            JunctionWater::InWater { cell } => field.cost[*cell].is_finite().then_some(field.cost[*cell]),
            JunctionWater::Shore { .. } => self.shore_cost(field, junction).map(|(cost, _)| cost),
        }
    }

    /// Cheapest wet cell on a dry junction's shore, by the field's cost.
    fn shore_cost(&self, field: &WaterField, junction: &str) -> Option<(f64, usize)> {
        let Some(JunctionWater::Shore { cells }) = self.junctions.get(junction) else { return None };
        cells
            .iter()
            .filter(|c| field.cost[**c].is_finite())
            .map(|c| (field.cost[*c], *c))
            .min_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)))
    }

    /// Dijkstra over wet cells from `sources` (cell, starting cost in seconds).
    fn search(&self, sources: &[(usize, f64)], speed_mps: f64) -> WaterField {
        let grid = &self.positions.grid;
        let mut cost = vec![f64::INFINITY; grid.len()];
        let mut prev = vec![u32::MAX; grid.len()];
        let mut heap = BinaryHeap::new();
        for &(cell, start) in sources {
            if self.body[cell] != 0 && start < cost[cell] {
                cost[cell] = start;
                heap.push(Visit { cost: start, cell });
            }
        }
        let step_s = grid.cell / speed_mps;
        while let Some(Visit { cost: at, cell }) = heap.pop() {
            if at > cost[cell] {
                continue;
            }
            for (next, step) in grid.neighbours(cell) {
                if self.body[next] == 0 {
                    continue;
                }
                let candidate = at + step * step_s;
                if candidate < cost[next] {
                    cost[next] = candidate;
                    prev[next] = cell as u32;
                    heap.push(Visit { cost: candidate, cell: next });
                }
            }
        }
        WaterField { cost, prev }
    }

    fn lonlat(&self, (x, y): (f64, f64)) -> [f64; 2] {
        self.positions.projection.to_lonlat(x, y)
    }
}

/// Costs (seconds) of one water search over the grid.
#[derive(Debug, Clone)]
pub struct WaterField {
    cost: Vec<f64>,
    prev: Vec<u32>,
}

impl WaterField {
    /// Cells from the search's source to `cell`.
    fn path_to(&self, cell: usize) -> Vec<usize> {
        let mut path = vec![cell];
        let mut at = cell;
        while self.prev[at] != u32::MAX {
            at = self.prev[at] as usize;
            path.push(at);
        }
        path.reverse();
        path
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
struct Visit {
    cost: f64,
    cell: usize,
}

impl Eq for Visit {}

impl Ord for Visit {
    fn cmp(&self, other: &Self) -> Ordering {
        // Min-heap on cost, then cell for a deterministic order.
        other.cost.total_cmp(&self.cost).then_with(|| other.cell.cmp(&self.cell))
    }
}

impl PartialOrd for Visit {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// How the victims are reached across a flood area.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum AreaTopology {
    /// The victims are in the water: the boat goes to them.
    Terminal,
    /// The victims are on a dry pocket near the water: the boat lands and
    /// the crew walks.
    Island,
}

impl AreaTopology {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Terminal => "AREA_TERMINAL",
            Self::Island => "AREA_ISLAND",
        }
    }
}

/// A boat trip across a flood area, from the victims to the staging point
/// where a road vehicle takes them. An unverified estimate.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct AreaPlan {
    pub topology: AreaTopology,
    pub victim_junction: String,
    pub staging_junction: String,
    /// Where the boat lands for an island (`[lon, lat]`).
    pub landing_point: Option<[f64; 2]>,
    pub walk_m: f64,
    pub walk_s: f64,
    pub water_m: f64,
    pub water_s: f64,
    /// Road time from the staging point to the nearest shelter with beds.
    pub road_s: f64,
    /// `[lon, lat]` from the victims (through the landing) to the staging
    /// point, simplified.
    pub path: Vec<[f64; 2]>,
}

impl AreaPlan {
    pub fn total_s(&self) -> f64 {
        self.walk_s + self.water_s + self.road_s
    }
}

#[derive(Debug, thiserror::Error, PartialEq)]
pub enum AreaPlanError {
    #[error("junction {0} has no position")]
    UnknownJunction(String),
    #[error("the victims are neither in a flood area nor within {0} m of one")]
    NotNearWater(f64),
    #[error("no staging point on the shore of the victims' water that the road fleet can use")]
    NoStaging,
}

/// Union of polygons filled on the grid: a cell is wet when its centre is
/// inside a polygon (even-odd rule within one polygon, so holes stay dry).
fn fill_polygon(grid: &Grid, projection: &Projection, polygon: &Polygon, wet: &mut [bool]) {
    // (row, x) where a ring edge crosses the row's centre line.
    let mut crossings: Vec<(usize, f64)> = Vec::new();
    for ring in polygon {
        let points: Vec<(f64, f64)> = ring.iter().map(|p| projection.to_xy(*p)).collect();
        for pair in points.windows(2) {
            let ((x1, y1), (x2, y2)) = (pair[0], pair[1]);
            if y1 == y2 {
                continue;
            }
            let (y_lo, y_hi) = (y1.min(y2), y1.max(y2));
            // Rows whose centre y is in [y_lo, y_hi).
            let r_first = ((y_lo - grid.y0) / grid.cell - 0.5).ceil().max(0.0) as i64;
            let r_last = ((y_hi - grid.y0) / grid.cell - 0.5).ceil() as i64 - 1;
            for r in r_first..=r_last.min(grid.rows as i64 - 1) {
                let yc = grid.y0 + (r as f64 + 0.5) * grid.cell;
                if yc < y_lo || yc >= y_hi {
                    continue;
                }
                let x = x1 + (yc - y1) * (x2 - x1) / (y2 - y1);
                crossings.push((r as usize, x));
            }
        }
    }
    crossings.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)));
    for row in crossings.chunk_by(|a, b| a.0 == b.0) {
        for span in row.as_chunks::<2>().0 {
            let r = span[0].0;
            // Columns whose centre x is in [xa, xb).
            let c_first = ((span[0].1 - grid.x0) / grid.cell - 0.5).ceil().max(0.0) as i64;
            let c_end = (((span[1].1 - grid.x0) / grid.cell - 0.5).ceil() as i64).min(grid.cols as i64);
            for c in c_first..c_end {
                wet[r * grid.cols + c as usize] = true;
            }
        }
    }
}

/// 8-connected components of wet cells, numbered from 1.
fn label_bodies(grid: &Grid, wet: &[bool]) -> (Vec<u32>, u32) {
    let mut body = vec![0u32; grid.len()];
    let mut next = 0u32;
    let mut queue = VecDeque::new();
    for start in 0..grid.len() {
        if !wet[start] || body[start] != 0 {
            continue;
        }
        next += 1;
        body[start] = next;
        queue.push_back(start);
        while let Some(cell) = queue.pop_front() {
            for (n, _) in grid.neighbours(cell) {
                if wet[n] && body[n] == 0 {
                    body[n] = next;
                    queue.push_back(n);
                }
            }
        }
    }
    (body, next)
}

/// Drop points that continue in the same direction as the previous step.
fn simplify(points: &[(f64, f64)]) -> Vec<(f64, f64)> {
    let mut out: Vec<(f64, f64)> = Vec::with_capacity(points.len());
    for &p in points {
        if out.last() == Some(&p) {
            continue;
        }
        if out.len() >= 2 {
            let (a, b) = (out[out.len() - 2], out[out.len() - 1]);
            let cross = (b.0 - a.0) * (p.1 - b.1) - (b.1 - a.1) * (p.0 - b.0);
            let dot = (b.0 - a.0) * (p.0 - b.0) + (b.1 - a.1) * (p.1 - b.1);
            if cross.abs() < 1e-6 && dot > 0.0 {
                out.pop();
            }
        }
        out.push(p);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const LON0: f64 = 76.35;
    const LAT0: f64 = 10.10;

    /// Junctions at metre offsets from a fixed corner; the first two pin the
    /// grid's extent so tests can reason in metres.
    fn positions(points: &[(&str, f64, f64)]) -> (Arc<JunctionPositions>, Projection) {
        let corner = Projection::new(LON0, LAT0);
        let mut all = vec![("pin-sw", 0.0, 0.0), ("pin-ne", 5_000.0, 5_000.0)];
        all.extend_from_slice(points);
        let positions = JunctionPositions::new(
            all.iter().map(|(id, x, y)| {
                let p = corner.to_lonlat(*x, *y);
                (id.to_string(), p[0], p[1])
            }),
            WATER_CELL_M,
        )
        .unwrap();
        (Arc::new(positions), corner)
    }

    fn rect(p: &Projection, x0: f64, y0: f64, x1: f64, y1: f64) -> Vec<[f64; 2]> {
        vec![p.to_lonlat(x0, y0), p.to_lonlat(x1, y0), p.to_lonlat(x1, y1), p.to_lonlat(x0, y1), p.to_lonlat(x0, y0)]
    }

    fn wet_area_m2(map: &WaterMap) -> f64 {
        map.stats().wet_cells as f64 * WATER_CELL_M * WATER_CELL_M
    }

    #[test]
    fn a_square_fills_its_area() {
        let (pos, p) = positions(&[]);
        let map = WaterMap::build(pos, &[vec![vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)]]]);
        let area = wet_area_m2(&map);
        assert!((area - 1_000_000.0).abs() <= 4.0 * 1_000.0 * WATER_CELL_M, "area {area}");
        assert_eq!(map.stats().bodies, 1);
    }

    #[test]
    fn a_hole_stays_dry_and_a_multipolygon_makes_two_bodies() {
        let (pos, p) = positions(&[("in-hole", 1_500.0, 1_500.0), ("in-ring", 1_100.0, 1_500.0)]);
        let ring = vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0), rect(&p, 1_300.0, 1_300.0, 1_700.0, 1_700.0)];
        let other = vec![rect(&p, 3_000.0, 3_000.0, 3_500.0, 3_500.0)];
        let map = WaterMap::build(pos, &[vec![ring, other]]);
        assert!(!map.in_water("in-hole"));
        assert!(map.in_water("in-ring"));
        // The ring is one body (it surrounds the hole), the far square another.
        assert_eq!(map.stats().bodies, 2);
        let expected = 1_000_000.0 - 160_000.0 + 250_000.0;
        assert!((wet_area_m2(&map) - expected).abs() <= 120_000.0, "area {}", wet_area_m2(&map));
    }

    #[test]
    fn overlapping_areas_are_a_union_not_a_xor() {
        let (pos, p) = positions(&[("both", 1_500.0, 1_500.0)]);
        let a = vec![vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)]];
        let b = vec![vec![rect(&p, 1_200.0, 1_200.0, 1_800.0, 1_800.0)]];
        let map = WaterMap::build(pos, &[a, b]);
        assert!(map.in_water("both"));
    }

    #[test]
    fn shore_is_within_sixty_metres_of_water() {
        let (pos, p) = positions(&[("near", 2_040.0, 1_500.0), ("far", 2_150.0, 1_500.0), ("wet", 1_500.0, 1_500.0)]);
        let map = WaterMap::build(pos, &[vec![vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)]]]);
        assert!(map.on_shore("near"));
        assert!(map.junction("far").is_none());
        assert!(map.in_water("wet"));
        assert_eq!(map.bodies_of("near"), vec![1]);
    }

    #[test]
    fn the_search_goes_around_an_island() {
        // Water 3 km x 1 km with a dry wall across most of it: the boat must
        // go round the end of the wall.
        let (pos, p) = positions(&[("victim", 1_200.0, 1_500.0), ("staging", 2_100.0, 1_500.0)]);
        let water = rect(&p, 1_000.0, 1_000.0, 2_050.0, 3_000.0);
        let wall = rect(&p, 1_500.0, 1_000.0, 1_600.0, 2_600.0);
        let map = WaterMap::build(pos, &[vec![vec![water, wall]]]);
        let candidates = HashMap::from([("staging".to_string(), 100.0)]);
        let plan = map.plan("victim", &candidates, 18.0).unwrap();
        assert_eq!(plan.topology, AreaTopology::Terminal);
        // Straight line is ~850 m; round the wall's end is over 2.4 km.
        assert!(plan.water_m > 2_400.0, "water {}", plan.water_m);
        assert!(plan.path.len() >= 4, "path bends round the wall: {:?}", plan.path.len());
        assert_eq!(plan.road_s, 100.0);
    }

    #[test]
    fn terminal_island_and_too_far() {
        let (pos, p) = positions(&[
            ("in-water", 1_500.0, 1_500.0),
            ("pocket", 2_300.0, 1_500.0),
            ("too-far", 2_700.0, 1_500.0),
            ("staging", 1_500.0, 950.0),
        ]);
        let map = WaterMap::build(pos, &[vec![vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)]]]);
        let candidates = HashMap::from([("staging".to_string(), 0.0)]);
        assert_eq!(map.plan("in-water", &candidates, 18.0).unwrap().topology, AreaTopology::Terminal);
        let island = map.plan("pocket", &candidates, 18.0).unwrap();
        assert_eq!(island.topology, AreaTopology::Island);
        assert!(island.walk_m > 290.0 && island.walk_m < 360.0, "walk {}", island.walk_m);
        assert!(island.landing_point.is_some());
        assert_eq!(map.plan("too-far", &candidates, 18.0), Err(AreaPlanError::NotNearWater(MAX_WALK_M)));
        assert!(matches!(map.plan("nowhere", &candidates, 18.0), Err(AreaPlanError::UnknownJunction(_))));
    }

    #[test]
    fn staging_minimises_water_plus_road_and_a_shelter_wins_a_tie() {
        let (pos, p) = positions(&[
            ("victim", 1_500.0, 1_500.0),
            ("west", 960.0, 1_500.0),
            ("east", 2_040.0, 1_500.0),
            ("east-shelter", 2_040.0, 1_500.000_1),
        ]);
        let map = WaterMap::build(pos, &[vec![vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)]]]);
        // West has a long road to a shelter; east is a shelter itself.
        let candidates = HashMap::from([
            ("west".to_string(), 900.0),
            ("east".to_string(), 0.0),
            ("east-shelter".to_string(), 0.0),
        ]);
        let plan = map.plan("victim", &candidates, 18.0).unwrap();
        assert!(plan.staging_junction.starts_with("east"));
        // With a free road at the west, the symmetric west wins on time.
        let candidates = HashMap::from([("west".to_string(), 0.0), ("east".to_string(), 600.0)]);
        assert_eq!(map.plan("victim", &candidates, 18.0).unwrap().staging_junction, "west");
        // An exact tie goes to the shorter road time, then the id.
        let candidates = HashMap::from([("east-shelter".to_string(), 0.0), ("east".to_string(), 0.0)]);
        assert_eq!(map.plan("victim", &candidates, 18.0).unwrap().staging_junction, "east");
    }

    #[test]
    fn no_staging_on_the_victims_water_is_an_error() {
        let (pos, p) = positions(&[("victim", 1_500.0, 1_500.0), ("other-shore", 3_540.0, 3_250.0)]);
        let a = vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)];
        let b = vec![rect(&p, 3_000.0, 3_000.0, 3_500.0, 3_500.0)];
        let map = WaterMap::build(pos, &[vec![a, b]]);
        let candidates = HashMap::from([("other-shore".to_string(), 0.0)]);
        assert_eq!(map.plan("victim", &candidates, 18.0), Err(AreaPlanError::NoStaging));
    }

    #[test]
    fn a_boat_in_the_water_launches_in_place_but_not_into_another_body() {
        let (pos, p) = positions(&[
            ("boat-in-water", 1_200.0, 1_200.0),
            ("boat-on-shore", 960.0, 1_500.0),
            ("boat-elsewhere", 3_250.0, 3_250.0),
            ("boat-dry", 4_500.0, 4_500.0),
            ("staging", 2_040.0, 1_500.0),
        ]);
        let a = vec![rect(&p, 1_000.0, 1_000.0, 2_000.0, 2_000.0)];
        let b = vec![rect(&p, 3_000.0, 3_000.0, 3_500.0, 3_500.0)];
        let map = WaterMap::build(pos, &[vec![a, b]]);
        let field = map.boat_field("boat-in-water", 18.0).unwrap();
        let t = map.time_to(&field, "staging").unwrap();
        assert!(t > 100.0 && t < 250.0, "time {t}");
        let shore = map.boat_field("boat-on-shore", 18.0).unwrap();
        assert!(map.time_to(&shore, "staging").is_some());
        let elsewhere = map.boat_field("boat-elsewhere", 18.0).unwrap();
        assert_eq!(map.time_to(&elsewhere, "staging"), None);
        assert!(map.boat_field("boat-dry", 18.0).is_none());
    }

    #[test]
    fn no_area_means_no_water() {
        let (pos, _) = positions(&[]);
        let map = WaterMap::build(pos, &[]);
        assert!(!map.has_water());
        assert_eq!(map.stats().bodies, 0);
    }

    #[test]
    fn geometry_validation() {
        let square = json!([[[76.3, 10.1], [76.31, 10.1], [76.31, 10.11], [76.3, 10.1]]]);
        assert_eq!(parse_area_geometry(&json!({"type": "Polygon", "coordinates": square})).unwrap().len(), 1);
        let multi = json!({"type": "MultiPolygon", "coordinates": [square, square]});
        assert_eq!(parse_area_geometry(&multi).unwrap().len(), 2);
        let point = json!({"type": "Point", "coordinates": [76.3, 10.1]});
        assert_eq!(parse_area_geometry(&point), Err(AreaGeometryError::Type("Point".into())));
        let open = json!({"type": "Polygon", "coordinates": [[[76.3, 10.1], [76.31, 10.1], [76.31, 10.11], [76.3, 10.2]]]});
        assert_eq!(parse_area_geometry(&open), Err(AreaGeometryError::Ring(0)));
        let range = json!({"type": "Polygon", "coordinates": [[[76.3, 100.0], [76.31, 10.1], [76.31, 10.11], [76.3, 100.0]]]});
        assert!(matches!(parse_area_geometry(&range), Err(AreaGeometryError::Range(_))));
        let mut big: Vec<Value> = (0..MAX_AREA_VERTICES).map(|i| json!([76.3 + i as f64 * 1e-7, 10.1])).collect();
        big.push(json!([76.3, 10.1]));
        let huge = json!({"type": "Polygon", "coordinates": [big]});
        assert!(matches!(parse_area_geometry(&huge), Err(AreaGeometryError::TooManyVertices(_, _))));
        assert_eq!(
            bounds(&parse_area_geometry(&json!({"type": "Polygon", "coordinates": square})).unwrap()),
            Some([76.3, 10.1, 76.31, 10.11])
        );
    }

    #[test]
    fn simplify_keeps_only_bends() {
        let points = [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0), (2.0, 1.0), (2.0, 2.0)];
        assert_eq!(simplify(&points), vec![(0.0, 0.0), (2.0, 0.0), (2.0, 2.0)]);
    }
}
