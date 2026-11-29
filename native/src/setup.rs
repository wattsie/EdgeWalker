//! Allowlisted startup receipts. Attempt IDs are public, independent of the lab
//! key, admission token and UDP challenge. Raw peer strings never enter a receipt.
use anyhow::{ensure, Result};
use serde::Serialize;
use serde_json::{json, Value};
use std::{env, io, time::Instant};

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    ControlConnect,
    Authentication,
    Admission,
    TcpConnect,
    TcpToken,
    TcpAccept,
    TcpConfigure,
    UdpBind,
    UdpJoin,
    JoinControl,
    UdpChallenge,
    ReadyControl,
}
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Cause {
    Timeout,
    Refused,
    Reset,
    Eof,
    BrokenPipe,
    Aborted,
    Unreachable,
    IoError,
    ProtocolError,
    AuthenticationFailed,
    CapacityRejected,
    OverloadRejected,
    PortsExhausted,
}
impl Cause {
    fn classify(stage: Stage, error: &anyhow::Error) -> Self {
        if let Some(io) = error.downcast_ref::<io::Error>() {
            return match io.kind() {
                io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => Self::Timeout,
                io::ErrorKind::ConnectionRefused => Self::Refused,
                io::ErrorKind::UnexpectedEof => Self::Eof,
                io::ErrorKind::ConnectionReset => Self::Reset,
                io::ErrorKind::BrokenPipe => Self::BrokenPipe,
                io::ErrorKind::ConnectionAborted => Self::Aborted,
                io::ErrorKind::NetworkUnreachable | io::ErrorKind::HostUnreachable => {
                    Self::Unreachable
                }
                _ => Self::IoError,
            };
        }
        if stage == Stage::Authentication {
            Self::AuthenticationFailed
        } else {
            Self::ProtocolError
        }
    }

    fn retryable(self, stage: Stage) -> bool {
        match stage {
            Stage::ControlConnect => {
                matches!(self, Self::Timeout | Self::Refused | Self::Unreachable)
            }
            Stage::Authentication | Stage::Admission => false,
            _ => matches!(
                self,
                Self::Timeout
                    | Self::Refused
                    | Self::Reset
                    | Self::Eof
                    | Self::BrokenPipe
                    | Self::Aborted
            ),
        }
    }
}

pub struct Attempt {
    pub id: String,
    pub progress: bool,
    gateway: bool,
    started: Instant,
}

impl Attempt {
    pub fn new(gateway: bool) -> Result<Self> {
        let local = if gateway {
            None
        } else {
            env::var_os("EDGEWALKER_ATTEMPT_ID")
        };
        let progress = local.is_some();
        let id = if let Some(id) = local {
            let id = id
                .into_string()
                .map_err(|_| anyhow::anyhow!("invalid local attempt ID"))?;
            Self::validate(&id)?;
            id
        } else {
            let mut bytes = [0u8; 16];
            getrandom::fill(&mut bytes)
                .map_err(|_| anyhow::anyhow!("attempt random source unavailable"))?;
            format!("{:032x}", u128::from_be_bytes(bytes))
        };
        Ok(Self {
            id,
            gateway,
            progress,
            started: Instant::now(),
        })
    }
    pub fn validate(id: &str) -> Result<()> {
        ensure!(
            id.len() == 32
                && id
                    .bytes()
                    .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f')),
            "invalid attempt ID"
        );
        Ok(())
    }
    pub fn elapsed_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }

    fn receipt(&self, stage: Stage, cause: Cause, os_error: Option<i32>) -> Value {
        let mut record = json!({"status":"setup_failure", "attempt_id":self.id,"stage":stage,
            "cause":cause,"elapsed_ms":self.elapsed_ms(),"retryable":cause.retryable(stage)});
        if let Some(number) = os_error {
            record["os_error"] = json!(number);
        }
        record
    }
    pub fn failure(&self, stage: Stage, cause: Cause, os_error: Option<i32>) {
        let receipt = self.receipt(stage, cause, os_error);
        if self.gateway {
            eprintln!("{receipt}");
        } else {
            println!("{receipt}");
        }
    }

    pub fn at<T>(&self, stage: Stage, op: impl FnOnce() -> Result<T>) -> Result<T> {
        op().map_err(|error| {
            let cause = Cause::classify(stage, &error);
            self.failure(
                stage,
                cause,
                error
                    .downcast_ref::<io::Error>()
                    .and_then(io::Error::raw_os_error),
            );
            // Avoid propagating deserializer input, socket details or proof bytes.
            anyhow::anyhow!("setup failure at {stage:?}: {cause:?}")
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn diagnostic_classification_preserves_transport_causes_and_retry_policy() {
        for (kind, cause) in [
            (io::ErrorKind::WouldBlock, Cause::Timeout),
            (io::ErrorKind::TimedOut, Cause::Timeout),
            (io::ErrorKind::ConnectionRefused, Cause::Refused),
            (io::ErrorKind::ConnectionReset, Cause::Reset),
            (io::ErrorKind::UnexpectedEof, Cause::Eof),
            (io::ErrorKind::BrokenPipe, Cause::BrokenPipe),
            (io::ErrorKind::ConnectionAborted, Cause::Aborted),
            (io::ErrorKind::NetworkUnreachable, Cause::Unreachable),
            (io::ErrorKind::PermissionDenied, Cause::IoError),
        ] {
            let err =
                anyhow::Error::from(io::Error::from(kind)).context("wrapped connection error");
            assert_eq!(Cause::classify(Stage::TcpToken, &err), cause);
            assert_eq!(
                cause.retryable(Stage::TcpToken),
                !matches!(cause, Cause::Unreachable | Cause::IoError)
            );
            assert!(!cause.retryable(Stage::Authentication));
        }
        let err = anyhow::anyhow!("arbitrary peer detail");
        assert_eq!(
            Cause::classify(Stage::Authentication, &err),
            Cause::AuthenticationFailed
        );
        assert_eq!(
            Cause::classify(Stage::UdpChallenge, &err),
            Cause::ProtocolError
        );
        assert!(!Cause::ProtocolError.retryable(Stage::ReadyControl));
    }

    #[test]
    fn independent_ids_and_receipts_only_contain_bounded_fields() -> Result<()> {
        let a = Attempt::new(true)?;
        let b = Attempt::new(true)?;
        assert_ne!(a.id, b.id);
        Attempt::validate(&a.id)?;
        for bad in ["", "metadata", &"A".repeat(32), &"é".repeat(16)] {
            assert!(Attempt::validate(bad).is_err());
        }
        let r = a.receipt(Stage::TcpToken, Cause::Eof, None);
        assert_eq!(r.as_object().unwrap().len(), 6);
        assert_eq!(r["stage"], "tcp_token");
        assert_eq!(r["cause"], "eof");
        assert_eq!(r["retryable"], true);
        assert_eq!(r["attempt_id"], a.id);
        Ok(())
    }
}
