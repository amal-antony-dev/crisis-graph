//! The production triage engine: LLM extraction, then the deterministic
//! steps that turn its candidate into a triage report: locating the victims
//! (finding F-1) and deciding which doubts block automatic dispatch.

use async_trait::async_trait;
use tracing::{error, info, warn};

use super::{EngineOutput, TriageEngine};
use crate::config::PipelineParams;
use crate::db::StateManager;
use crate::ingestion::location_policy::{choose_location, DescribedFix, DeviceFix};
use crate::ingestion::{SpatialResolver, TriageExtractor};
use crate::models::{blocking_review_reasons, LocationSource, SosAlert, TriageReport, UncertaintyWaterfall};

/// Extraction with a self-hosted or hosted model, and victim location on the
/// road graph of `dataset`.
#[derive(Clone)]
pub struct ExtractionEngine {
    extractor: TriageExtractor,
    state: StateManager,
    dataset: String,
    on_scene_radius_m: f64,
}

impl ExtractionEngine {
    pub fn new(extractor: TriageExtractor, state: StateManager, params: &PipelineParams) -> Self {
        Self {
            extractor,
            state,
            dataset: params.graph_dataset.clone(),
            on_scene_radius_m: params.on_scene_radius_m,
        }
    }

    /// Finding F-1: set `resolved_junction_id` and `location_source` to the
    /// victims' position. The caller's position is used only when the caller
    /// is on scene (stated, or within the on-scene radius of the described
    /// place). Returns a review reason when the position cannot be used for
    /// automatic dispatch.
    pub async fn locate_victims(&self, sos: &SosAlert, triage: &mut TriageReport) -> Option<String> {
        let on_scene = triage.victim_profile.as_ref().and_then(|p| p.reporter_on_scene);
        let described = self.described_fix(triage, sos).await;
        let device = self.device_fix(sos, described.as_ref()).await;
        let decision = choose_location(on_scene, described, device, self.on_scene_radius_m);
        triage.resolved_junction_id = decision.junction_id;
        triage.location_source = decision.source;
        decision.review_reason
    }

    /// The place named in the message: the extractor's lexical match, a
    /// landmark anywhere in the text, or coordinates written in the text.
    async fn described_fix(&self, triage: &TriageReport, sos: &SosAlert) -> Option<DescribedFix> {
        if let Some(junction_id) = triage.resolved_junction_id.clone() {
            return Some(DescribedFix { junction_id, source: LocationSource::Described });
        }
        if let Some(junction_id) = SpatialResolver::new().resolve(&sos.raw_text) {
            info!("Resolved SOS message landmark -> {}", junction_id);
            return Some(DescribedFix { junction_id, source: LocationSource::Described });
        }
        let (lat, lon) = SpatialResolver::parse_coordinates(&sos.raw_text)?;
        self.snap(lat, lon, 1000.0)
            .await
            .map(|junction_id| DescribedFix { junction_id, source: LocationSource::TextCoordinates })
    }

    /// The caller's device position snapped to a junction, with its distance
    /// to the described place.
    async fn device_fix(&self, sos: &SosAlert, described: Option<&DescribedFix>) -> Option<DeviceFix> {
        let (lat, lon) = (sos.latitude?, sos.longitude?);
        info!("Device telemetry coordinates ({lat}, {lon}, accuracy: {:?}m) provided with SOS.", sos.accuracy_m);
        let junction_id = self.snap(lat, lon, sos.accuracy_m.unwrap_or(1000.0).max(50.0)).await?;
        let distance_to_described_m = match described {
            Some(described) => self
                .state
                .distance_to_junction(&self.dataset, &described.junction_id, lat, lon)
                .await
                .unwrap_or_else(|e| {
                    warn!("Distance to described junction failed: {e}");
                    None
                }),
            None => None,
        };
        Some(DeviceFix {
            junction_id,
            // Unknown accuracy does not widen the on-scene radius.
            accuracy_m: sos.accuracy_m.unwrap_or(0.0),
            distance_to_described_m,
        })
    }

    async fn snap(&self, lat: f64, lon: f64, radius_m: f64) -> Option<String> {
        info!("Snapping coordinates ({lat}, {lon}, radius: {radius_m:.0}m) to nearest junction...");
        match self.state.find_nearest_junction(&self.dataset, lat, lon, radius_m).await {
            Ok(Some((junction_id, dist))) => {
                info!("Snapped coordinates ({lat}, {lon}) -> {junction_id} ({dist:.1} m away)");
                Some(junction_id)
            }
            Ok(None) => {
                warn!("No road junction found within {radius_m:.0}m of ({lat}, {lon})");
                None
            }
            Err(e) => {
                warn!("Spatial snapper query error: {e}");
                None
            }
        }
    }

}

#[async_trait]
impl TriageEngine for ExtractionEngine {
    async fn triage(&self, alert: &SosAlert) -> Result<EngineOutput, String> {
        let mut triage = match self.extractor.extract(alert).await {
            Ok(triage) => triage,
            Err(e) => {
                error!("Triage extraction failed: {e}");
                return Err(format!("TriageExtractionError: {e}"));
            }
        };
        let mut errors = Vec::new();
        if let Some(reason) = self.locate_victims(alert, &mut triage).await {
            warn!("Victim location needs review: {reason}");
            errors.push(format!("TriageRequiresHumanReview: {reason}"));
        }
        info!(
            "Extracted candidate: victim_junction={:?}, headcount={:?}, asset={:?}, hazards={}, review={}, latency_ms={}",
            triage.resolved_junction_id, triage.headcount, triage.required_asset,
            triage.hazards.len(), triage.needs_human_review, triage.inference.latency_ms
        );
        // Hazards extracted from a citizen report are candidates only. They
        // never change the operational overlay without verification (T7).
        for hazard in &triage.hazards {
            info!(
                "Recorded candidate hazard extraction for verification: segment={:?}, status={:?}, duration_hours={:?}",
                hazard.road_segment, hazard.status, hazard.duration_hours
            );
        }

        let waterfall = UncertaintyWaterfall::resolve(alert, &triage);
        if waterfall.location_missing {
            errors.push(format!("TriageLocationResolutionFailed: {:?}", triage.victim_location_raw));
            if let Some(dial_alert) = &waterfall.dispatcher_dial_alert {
                warn!("{dial_alert}");
            }
            errors.push("TriageRequiresHumanReview: Victim location was not provided".to_string());
        } else {
            // The victims are located: see `blocking_review_reasons`.
            let blocking = blocking_review_reasons(&triage.uncertainty_reasons);
            if !blocking.is_empty() {
                errors.push(format!("TriageRequiresHumanReview: {}", blocking.join("; ")));
            }
        }
        Ok(EngineOutput { triage, errors })
    }
}
