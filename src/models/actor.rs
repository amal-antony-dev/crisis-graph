//! Who is acting: operator roles and what each may do. Commands check the
//! permission before changing anything, and record the actor in the audit.

use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ActorRole {
    Observer,
    Dispatcher,
    HazardVerifier,
    Responder,
    EocAdmin,
    SystemService,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Permission {
    ReadOperations,
    IngestIncident,
    AdvancePipeline,
    ReviewIncident,
    AssignDispatch,
    AcknowledgeAssignment,
    UpdateResponderStatus,
    CloseIncident,
    VerifyHazard,
    AdministerSystem,
}

/// Trusted identity, built only after an operator token has been validated
/// (`api::auth`) or for a system role. Handlers must never build this from
/// unverified headers.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ActorContext {
    pub actor_id: String,
    pub roles: BTreeSet<ActorRole>,
}

impl ActorContext {
    pub fn new(actor_id: impl Into<String>, roles: impl IntoIterator<Item = ActorRole>) -> Self {
        Self {
            actor_id: actor_id.into(),
            roles: roles.into_iter().collect(),
        }
    }

    pub fn can(&self, permission: Permission) -> bool {
        use ActorRole::*;
        use Permission::*;

        self.roles.iter().any(|role| match role {
            EocAdmin => true,
            Observer => matches!(permission, ReadOperations),
            Dispatcher => matches!(
                permission,
                ReadOperations | ReviewIncident | AssignDispatch | CloseIncident
            ),
            HazardVerifier => matches!(permission, ReadOperations | VerifyHazard),
            Responder => matches!(
                permission,
                ReadOperations | AcknowledgeAssignment | UpdateResponderStatus
            ),
            SystemService => matches!(permission, IngestIncident | AdvancePipeline),
        })
    }
}
