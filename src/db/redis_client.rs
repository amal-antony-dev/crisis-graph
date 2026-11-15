use redis::aio::ConnectionManager;
use redis::streams::{StreamAutoClaimReply, StreamId, StreamReadReply};
use std::collections::HashMap;
use redis::FromRedisValue;
use crate::config::Config;

/// A stream entry with its fields decoded as strings.
#[derive(Debug, Clone, PartialEq)]
pub struct StreamMessage {
    pub id: String,
    pub fields: HashMap<String, String>,
}

impl StreamMessage {
    fn from_stream_id(entry: &StreamId) -> Self {
        let fields = entry
            .map
            .iter()
            .filter_map(|(k, v)| String::from_redis_value(v).ok().map(|v| (k.clone(), v)))
            .collect();
        Self { id: entry.id.clone(), fields }
    }

    pub fn field(&self, name: &str) -> Option<&str> {
        self.fields.get(name).map(String::as_str)
    }
}

#[derive(Clone)]
pub struct RedisClient {
    pub manager: ConnectionManager,
    client: redis::Client,
}

impl RedisClient {
    pub async fn connect(config: &Config) -> Result<Self, Box<dyn std::error::Error + Send + Sync>> {
        let client = redis::Client::open(config.redis_url())?;
        let manager = ConnectionManager::new(client.clone()).await?;
        Ok(Self { manager, client })
    }

    /// A client on its own connection. Blocking reads (`XREAD BLOCK`) must
    /// use one: on the shared multiplexed connection they would hold up
    /// every other command of the process until they return.
    pub async fn dedicated(&self) -> Result<Self, Box<dyn std::error::Error + Send + Sync>> {
        let manager = ConnectionManager::new(self.client.clone()).await?;
        Ok(Self { manager, client: self.client.clone() })
    }

    /// Healthcheck ping
    pub async fn ping(&self) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let pong: String = redis::cmd("PING").query_async(&mut conn).await?;
        if pong == "PONG" {
            Ok(())
        } else {
            Err("Unexpected Redis PING response".into())
        }
    }

    /// Append a message with several named fields to a stream (XADD key * f v ...).
    pub async fn xadd_fields(
        &self,
        stream_key: &str,
        fields: &[(&str, &str)],
    ) -> Result<String, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let mut cmd = redis::cmd("XADD");
        cmd.arg(stream_key).arg("*");
        for (field, value) in fields {
            cmd.arg(*field).arg(*value);
        }
        let id: String = cmd.query_async(&mut conn).await?;
        Ok(id)
    }

    /// Ensure a consumer group exists, reading from the *start* of the stream
    /// so messages published before the group existed are not skipped.
    pub async fn ensure_group_from_start(&self, stream_key: &str, group_name: &str) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let res: Result<(), redis::RedisError> = redis::cmd("XGROUP")
            .arg("CREATE")
            .arg(stream_key)
            .arg(group_name)
            .arg("0")
            .arg("MKSTREAM")
            .query_async(&mut conn)
            .await;
        match res {
            Ok(_) => Ok(()),
            Err(e) if e.to_string().contains("BUSYGROUP") => Ok(()),
            Err(e) => Err(e.into()),
        }
    }

    /// Read new messages for a consumer (XREADGROUP ... >), with all fields.
    pub async fn read_group(
        &self,
        stream_key: &str,
        group_name: &str,
        consumer_name: &str,
        count: usize,
        block_ms: usize,
    ) -> Result<Vec<StreamMessage>, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: Option<StreamReadReply> = redis::cmd("XREADGROUP")
            .arg("GROUP")
            .arg(group_name)
            .arg(consumer_name)
            .arg("COUNT")
            .arg(count)
            .arg("BLOCK")
            .arg(block_ms)
            .arg("STREAMS")
            .arg(stream_key)
            .arg(">")
            .query_async(&mut conn)
            .await?;
        Ok(reply
            .map(|r| {
                r.keys
                    .iter()
                    .flat_map(|k| k.ids.iter().map(StreamMessage::from_stream_id))
                    .collect()
            })
            .unwrap_or_default())
    }

    /// Read messages after `last_id` without a consumer group (XREAD), so
    /// every reader sees every message. `last_id = "$"` means only new ones.
    pub async fn read_after(
        &self,
        stream_key: &str,
        last_id: &str,
        count: usize,
        block_ms: usize,
    ) -> Result<Vec<StreamMessage>, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: Option<StreamReadReply> = redis::cmd("XREAD")
            .arg("COUNT")
            .arg(count)
            .arg("BLOCK")
            .arg(block_ms)
            .arg("STREAMS")
            .arg(stream_key)
            .arg(last_id)
            .query_async(&mut conn)
            .await?;
        Ok(reply
            .map(|r| {
                r.keys
                    .iter()
                    .flat_map(|k| k.ids.iter().map(StreamMessage::from_stream_id))
                    .collect()
            })
            .unwrap_or_default())
    }

    /// Messages after `after_id` (exclusive), oldest first, without
    /// blocking (XRANGE). Used to replay what a reconnecting reader missed.
    pub async fn range_after(
        &self,
        stream_key: &str,
        after_id: &str,
        count: usize,
    ) -> Result<Vec<StreamMessage>, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: redis::streams::StreamRangeReply = redis::cmd("XRANGE")
            .arg(stream_key)
            .arg(format!("({after_id}"))
            .arg("+")
            .arg("COUNT")
            .arg(count)
            .query_async(&mut conn)
            .await?;
        Ok(reply.ids.iter().map(StreamMessage::from_stream_id).collect())
    }

    /// The newest `count` messages, newest first (XREVRANGE).
    pub async fn latest(
        &self,
        stream_key: &str,
        count: usize,
    ) -> Result<Vec<StreamMessage>, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: redis::streams::StreamRangeReply = redis::cmd("XREVRANGE")
            .arg(stream_key)
            .arg("+")
            .arg("-")
            .arg("COUNT")
            .arg(count)
            .query_async(&mut conn)
            .await?;
        Ok(reply.ids.iter().map(StreamMessage::from_stream_id).collect())
    }

    /// ID of the newest message in a stream, or `0-0` if it is empty, so a
    /// reader can start after it without the race of `$`.
    pub async fn last_stream_id(&self, stream_key: &str) -> Result<String, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: redis::streams::StreamRangeReply = redis::cmd("XREVRANGE")
            .arg(stream_key)
            .arg("+")
            .arg("-")
            .arg("COUNT")
            .arg(1)
            .query_async(&mut conn)
            .await?;
        Ok(reply.ids.first().map(|e| e.id.clone()).unwrap_or_else(|| "0-0".to_string()))
    }

    /// Take over messages another consumer claimed but has not acknowledged
    /// for at least `min_idle_ms` (e.g. it crashed). XAUTOCLAIM.
    pub async fn autoclaim(
        &self,
        stream_key: &str,
        group_name: &str,
        consumer_name: &str,
        min_idle_ms: u64,
        count: usize,
    ) -> Result<Vec<StreamMessage>, Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let reply: StreamAutoClaimReply = redis::cmd("XAUTOCLAIM")
            .arg(stream_key)
            .arg(group_name)
            .arg(consumer_name)
            .arg(min_idle_ms)
            .arg("0-0")
            .arg("COUNT")
            .arg(count)
            .query_async(&mut conn)
            .await?;
        Ok(reply.claimed.iter().map(StreamMessage::from_stream_id).collect())
    }

    /// Acknowledge a processed stream message (XACK)
    pub async fn xack(&self, stream_key: &str, group_name: &str, message_id: &str) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let mut conn = self.manager.clone();
        let _: () = redis::cmd("XACK")
            .arg(stream_key)
            .arg(group_name)
            .arg(message_id)
            .query_async(&mut conn)
            .await?;
        Ok(())
    }

}
