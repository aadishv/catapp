use std::{
    collections::HashSet,
    fs::File,
    io::{BufReader, BufWriter, Cursor, Write},
    path::{Path, PathBuf},
    process::Stdio,
    sync::{Arc, Mutex},
    time::Instant,
};

use anyhow::{Context, Result, anyhow, bail};
use aws_config::BehaviorVersion;
use aws_sdk_s3::{Client as S3Client, config::Region, primitives::ByteStream};
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
use clap::Parser;
use dashmap::DashSet;
use exif::{In, Reader as ExifReader, Tag};
use futures::future::try_join_all;
use image::{DynamicImage, ImageReader, RgbaImage, imageops::FilterType};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use sha2::{Digest, Sha256};
use tokio::{process::Command, sync::Semaphore, task::JoinSet};
use tracing::{error, info, warn};
use walkdir::WalkDir;

const CACHE_CONTROL: &str = "public,max-age=31536000,immutable";
const SUPPORTED_EXTENSIONS: &[&str] = &["jpg", "jpeg", "png", "webp", "gif"];

#[derive(Parser, Debug, Clone)]
#[command(about = "Resumable cat archive image ingestion pipeline")]
struct Args {
    #[arg(long, default_value = "/home/ec2-user/cat-download/archives")]
    archive_dir: PathBuf,

    #[arg(long, default_value = "/home/ec2-user/cat-download/work")]
    work_dir: PathBuf,

    #[arg(long, default_value = "/home/ec2-user/cat-download/ingest.sqlite")]
    db: PathBuf,

    #[arg(long, env = "CATAPP_BUCKET")]
    bucket: String,

    #[arg(long, default_value = "us-east-1")]
    region: String,

    #[arg(long, default_value = "photos")]
    prefix: String,

    #[arg(long, default_value = "index.json")]
    manifest_key: String,

    #[arg(long, default_value_t = 48)]
    image_jobs: usize,

    #[arg(long, default_value_t = 128)]
    upload_jobs: usize,

    #[arg(long, default_value_t = 250_000_000)]
    max_pixels: u64,

    #[arg(long, default_value_t = 84.0)]
    quality_1600: f32,

    #[arg(long, default_value_t = 82.0)]
    quality_768: f32,

    #[arg(long, default_value_t = 80.0)]
    quality_320: f32,

    #[arg(long, default_value_t = 35.0)]
    placeholder_quality: f32,

    /// Encode and checkpoint, but do not call S3. Use a separate --db.
    #[arg(long)]
    dry_run: bool,

    /// Process at most this many previously unseen images. Intended for smoke tests.
    #[arg(long)]
    limit: Option<usize>,

    /// Keep successfully processed extracted archive directories.
    #[arg(long)]
    keep_work: bool,
}

#[derive(Debug, Serialize)]
struct PhotoManifest {
    id: String,
    taken_at: Option<String>,
    title: String,
    w: u32,
    h: u32,
    thumb: String,
    small: String,
    medium: String,
    placeholder: String,
}

struct EncodedPhoto {
    width: u32,
    height: u32,
    webp_320: Vec<u8>,
    webp_768: Vec<u8>,
    webp_1600: Vec<u8>,
    placeholder_b64: String,
}

#[derive(Default, Debug)]
struct ArchiveStats {
    completed: usize,
    duplicates: usize,
    quarantined: usize,
    retryable_failures: usize,
}

#[derive(Debug)]
enum PhotoOutcome {
    Completed,
    Duplicate,
    Quarantined,
    RetryableFailure,
}

struct Shared {
    args: Args,
    s3: S3Client,
    db: Arc<Mutex<Connection>>,
    claimed: Arc<DashSet<String>>,
    image_sem: Arc<Semaphore>,
    upload_sem: Arc<Semaphore>,
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "cat_ingest=info".into()),
        )
        .init();

    let args = Args::parse();
    validate_args(&args)?;
    std::fs::create_dir_all(&args.work_dir)?;
    if let Some(parent) = args.db.parent() {
        std::fs::create_dir_all(parent)?;
    }

    let connection =
        Connection::open(&args.db).with_context(|| format!("opening {}", args.db.display()))?;
    initialize_db(&connection)?;
    let done_ids = load_done_ids(&connection)?;

    let sdk_config = aws_config::defaults(BehaviorVersion::latest())
        .region(Region::new(args.region.clone()))
        .load()
        .await;
    let shared = Arc::new(Shared {
        image_sem: Arc::new(Semaphore::new(args.image_jobs)),
        upload_sem: Arc::new(Semaphore::new(args.upload_jobs)),
        claimed: Arc::new(done_ids.into_iter().collect()),
        db: Arc::new(Mutex::new(connection)),
        s3: S3Client::new(&sdk_config),
        args: args.clone(),
    });

    let archives = discover_archives(&args.archive_dir)?;
    if archives.is_empty() {
        bail!(
            "no Cats.*.7z archives found in {}",
            args.archive_dir.display()
        );
    }
    let pending: Vec<_> = archives
        .iter()
        .filter(|path| !archive_is_done(&shared.db, archive_name(path)).unwrap_or(false))
        .cloned()
        .collect();

    info!(
        archives = archives.len(),
        pending = pending.len(),
        completed_photos = shared.claimed.len(),
        dry_run = args.dry_run,
        "starting ingest"
    );

    if !pending.is_empty() {
        run_archives(shared.clone(), pending).await?;
    }

    let all_done = archives
        .iter()
        .all(|path| archive_is_done(&shared.db, archive_name(path)).unwrap_or(false));
    if all_done && args.limit.is_none() {
        let count = write_and_upload_manifest(shared.clone()).await?;
        info!(photos = count, key = %args.manifest_key, "manifest complete");
    } else {
        warn!("not writing final manifest because not all archives completed or --limit was used");
    }

    let (photos, errors, finished_archives) = db_counts(&shared.db)?;
    info!(photos, errors, finished_archives, "ingest stopped");
    Ok(())
}

fn validate_args(args: &Args) -> Result<()> {
    if args.image_jobs == 0 || args.upload_jobs == 0 {
        bail!("job counts must be greater than zero");
    }
    if !args.archive_dir.is_dir() {
        bail!(
            "archive directory does not exist: {}",
            args.archive_dir.display()
        );
    }
    if !args.dry_run && args.bucket.trim().is_empty() {
        bail!("--bucket cannot be empty");
    }
    Ok(())
}

fn initialize_db(db: &Connection) -> Result<()> {
    db.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA synchronous=NORMAL;
         CREATE TABLE IF NOT EXISTS photos (
           id TEXT PRIMARY KEY,
           manifest_json TEXT NOT NULL,
           source_archive TEXT NOT NULL,
           source_path TEXT NOT NULL,
           completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
         );
         CREATE TABLE IF NOT EXISTS errors (
           source_archive TEXT NOT NULL,
           source_path TEXT NOT NULL,
           error TEXT NOT NULL,
           created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
           PRIMARY KEY(source_archive, source_path)
         );
         CREATE TABLE IF NOT EXISTS archives (
           name TEXT PRIMARY KEY,
           status TEXT NOT NULL,
           completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
         );",
    )?;
    Ok(())
}

fn load_done_ids(db: &Connection) -> Result<HashSet<String>> {
    let mut stmt = db.prepare("SELECT id FROM photos")?;
    let ids = stmt.query_map([], |row| row.get::<_, String>(0))?;
    Ok(ids.collect::<std::result::Result<HashSet<_>, _>>()?)
}

fn discover_archives(dir: &Path) -> Result<Vec<PathBuf>> {
    let mut paths: Vec<_> = std::fs::read_dir(dir)?
        .filter_map(|entry| entry.ok().map(|entry| entry.path()))
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with("Cats.") && name.ends_with(".7z"))
        })
        .collect();
    paths.sort();
    Ok(paths)
}

fn archive_name(path: &Path) -> &str {
    path.file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("unknown")
}

fn archive_is_done(db: &Arc<Mutex<Connection>>, name: &str) -> Result<bool> {
    let db = db.lock().map_err(|_| anyhow!("database lock poisoned"))?;
    let value = db
        .query_row(
            "SELECT status FROM archives WHERE name = ?1",
            [name],
            |row| row.get::<_, String>(0),
        )
        .optional()?;
    Ok(value.as_deref() == Some("done"))
}

fn mark_archive_done(db: &Arc<Mutex<Connection>>, name: &str) -> Result<()> {
    let db = db.lock().map_err(|_| anyhow!("database lock poisoned"))?;
    db.execute(
        "INSERT INTO archives(name, status) VALUES(?1, 'done')
         ON CONFLICT(name) DO UPDATE SET status='done', completed_at=CURRENT_TIMESTAMP",
        [name],
    )?;
    Ok(())
}

async fn run_archives(shared: Arc<Shared>, archives: Vec<PathBuf>) -> Result<()> {
    let mut extracted = Some(tokio::spawn(extract_archive(
        archives[0].clone(),
        shared.args.work_dir.clone(),
    )));
    let mut seen_this_run = 0usize;

    for (index, archive) in archives.iter().enumerate() {
        let work_dir = extracted
            .take()
            .ok_or_else(|| anyhow!("missing prefetched archive"))?
            .await
            .context("extract task panicked")??;

        let next_extract = archives
            .get(index + 1)
            .map(|next| tokio::spawn(extract_archive(next.clone(), shared.args.work_dir.clone())));

        let remaining = shared
            .args
            .limit
            .map(|limit| limit.saturating_sub(seen_this_run));
        if remaining == Some(0) {
            warn!("reached --limit");
            break;
        }

        let started = Instant::now();
        let stats = process_archive(shared.clone(), archive, &work_dir, remaining).await?;
        seen_this_run += stats.completed + stats.quarantined;
        info!(
            archive = archive_name(archive),
            completed = stats.completed,
            duplicates = stats.duplicates,
            quarantined = stats.quarantined,
            retryable_failures = stats.retryable_failures,
            seconds = started.elapsed().as_secs_f32(),
            "archive processed"
        );

        let complete_archive = stats.retryable_failures == 0
            && shared.args.limit.is_none_or(|limit| seen_this_run < limit);
        if complete_archive {
            mark_archive_done(&shared.db, archive_name(archive))?;
            if !shared.args.keep_work {
                tokio::fs::remove_dir_all(&work_dir)
                    .await
                    .with_context(|| {
                        format!("removing completed work directory {}", work_dir.display())
                    })?;
            }
        } else {
            warn!(
                archive = archive_name(archive),
                "retaining work directory for retry"
            );
        }

        if let Some(next) = next_extract {
            extracted = Some(next);
        }
    }
    Ok(())
}

async fn extract_archive(archive: PathBuf, work_root: PathBuf) -> Result<PathBuf> {
    let stem = archive
        .file_stem()
        .and_then(|s| s.to_str())
        .ok_or_else(|| anyhow!("bad archive filename: {}", archive.display()))?;
    let work_dir = work_root.join(stem);
    let marker = work_dir.join(".extracted");
    if marker.is_file() {
        return Ok(work_dir);
    }
    if work_dir.exists() {
        tokio::fs::remove_dir_all(&work_dir).await?;
    }
    tokio::fs::create_dir_all(&work_dir).await?;

    info!(archive = archive_name(&archive), "extracting");
    let output = Command::new("7z")
        .arg("x")
        .arg("-y")
        .arg(format!("-o{}", work_dir.display()))
        .arg(&archive)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
        .await
        .with_context(|| format!("launching 7z for {}", archive.display()))?;
    if !output.status.success() {
        bail!(
            "7z failed for {}: {}",
            archive.display(),
            String::from_utf8_lossy(&output.stderr)
        );
    }
    tokio::fs::write(&marker, b"ok\n").await?;
    Ok(work_dir)
}

async fn process_archive(
    shared: Arc<Shared>,
    archive: &Path,
    work_dir: &Path,
    limit: Option<usize>,
) -> Result<ArchiveStats> {
    let archive_name = archive_name(archive).to_owned();
    let mut paths = Vec::new();
    for entry in WalkDir::new(work_dir).follow_links(false) {
        let entry = entry?;
        if !entry.file_type().is_file()
            || entry.path().file_name().is_some_and(|n| n == ".extracted")
        {
            continue;
        }
        let extension = entry
            .path()
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if SUPPORTED_EXTENSIONS.contains(&extension.as_str()) {
            paths.push(entry.into_path());
        } else {
            record_quarantine(
                &shared.db,
                &archive_name,
                entry.path(),
                &format!("unsupported extension: {extension}"),
            )?;
        }
    }
    paths.sort();
    if let Some(limit) = limit {
        paths.truncate(limit);
    }

    let mut tasks = JoinSet::new();
    for path in paths {
        let shared = shared.clone();
        let archive_name = archive_name.clone();
        tasks.spawn(async move { process_photo(shared, archive_name, path).await });
    }

    let total = tasks.len();
    info!(archive = %archive_name, images = total, "image queue ready");
    let mut stats = ArchiveStats::default();
    let mut processed = 0usize;
    while let Some(result) = tasks.join_next().await {
        match result.context("image task panicked")? {
            PhotoOutcome::Completed => stats.completed += 1,
            PhotoOutcome::Duplicate => stats.duplicates += 1,
            PhotoOutcome::Quarantined => stats.quarantined += 1,
            PhotoOutcome::RetryableFailure => stats.retryable_failures += 1,
        }
        processed += 1;
        if processed % 250 == 0 || processed == total {
            info!(
                archive = %archive_name,
                processed,
                total,
                completed = stats.completed,
                duplicates = stats.duplicates,
                quarantined = stats.quarantined,
                retryable_failures = stats.retryable_failures,
                "image progress"
            );
        }
    }
    Ok(stats)
}

async fn process_photo(shared: Arc<Shared>, archive: String, path: PathBuf) -> PhotoOutcome {
    let image_permit = match shared.image_sem.clone().acquire_owned().await {
        Ok(permit) => permit,
        Err(_) => return PhotoOutcome::RetryableFailure,
    };
    let bytes = match tokio::fs::read(&path).await {
        Ok(bytes) => bytes,
        Err(err) => {
            error!(path = %path.display(), error = %err, "reading image failed");
            return PhotoOutcome::RetryableFailure;
        }
    };
    let id = source_id(&path, &bytes);
    if !shared.claimed.insert(id.clone()) {
        return PhotoOutcome::Duplicate;
    }

    let args = shared.args.clone();
    let encoded = tokio::task::spawn_blocking(move || encode_photo(&bytes, &args)).await;
    drop(image_permit);
    let encoded = match encoded {
        Ok(Ok(encoded)) => encoded,
        Ok(Err(err)) => {
            warn!(path = %path.display(), error = %err, "quarantining image");
            if let Err(db_err) = record_quarantine(&shared.db, &archive, &path, &err.to_string()) {
                error!(error = %db_err, "recording quarantine failed");
            }
            return PhotoOutcome::Quarantined;
        }
        Err(err) => {
            shared.claimed.remove(&id);
            error!(path = %path.display(), error = %err, "encoder task panicked");
            return PhotoOutcome::RetryableFailure;
        }
    };

    let root = object_root(&shared.args.prefix, &id);
    let key_320 = format!("{root}/320.webp");
    let key_768 = format!("{root}/768.webp");
    let key_1600 = format!("{root}/1600.webp");
    if !shared.args.dry_run {
        let uploads = [
            (key_320.clone(), encoded.webp_320),
            (key_768.clone(), encoded.webp_768),
            (key_1600.clone(), encoded.webp_1600),
        ]
        .into_iter()
        .map(|(key, body)| upload_webp(shared.clone(), key, body));
        if let Err(err) = try_join_all(uploads).await {
            shared.claimed.remove(&id);
            error!(path = %path.display(), error = %err, "S3 upload failed; will retry");
            return PhotoOutcome::RetryableFailure;
        }
    }

    let manifest = PhotoManifest {
        id: id.clone(),
        taken_at: None,
        title: String::new(),
        w: encoded.width,
        h: encoded.height,
        thumb: key_320,
        small: key_768,
        medium: key_1600,
        placeholder: encoded.placeholder_b64,
    };
    let manifest_json = match serde_json::to_string(&manifest) {
        Ok(json) => json,
        Err(err) => {
            shared.claimed.remove(&id);
            error!(error = %err, "serializing manifest failed");
            return PhotoOutcome::RetryableFailure;
        }
    };
    if let Err(err) = store_photo(&shared.db, &id, &manifest_json, &archive, &path) {
        shared.claimed.remove(&id);
        error!(error = %err, "checkpointing photo failed");
        return PhotoOutcome::RetryableFailure;
    }
    PhotoOutcome::Completed
}

fn source_id(path: &Path, bytes: &[u8]) -> String {
    if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
        if stem.len() == 64 && stem.bytes().all(|b| b.is_ascii_hexdigit()) {
            return stem.to_ascii_lowercase();
        }
    }
    format!("{:x}", Sha256::digest(bytes))
}

fn object_root(prefix: &str, id: &str) -> String {
    let prefix = prefix.trim_matches('/');
    if prefix.is_empty() {
        format!("{}/{id}", &id[..2])
    } else {
        format!("{prefix}/{}/{id}", &id[..2])
    }
}

fn encode_photo(bytes: &[u8], args: &Args) -> Result<EncodedPhoto> {
    if bytes.is_empty() {
        bail!("empty image");
    }
    let dimensions_reader = ImageReader::new(Cursor::new(bytes)).with_guessed_format()?;
    let (raw_width, raw_height) = dimensions_reader.into_dimensions()?;
    let pixels = u64::from(raw_width) * u64::from(raw_height);
    if pixels == 0 || pixels > args.max_pixels {
        bail!("invalid or excessive dimensions: {raw_width}x{raw_height} ({pixels} pixels)");
    }

    let mut image_reader = ImageReader::new(Cursor::new(bytes)).with_guessed_format()?;
    image_reader.no_limits();
    let image = image_reader.decode()?;
    let image = apply_exif_orientation(image, exif_orientation(bytes));
    let rgba = image.to_rgba8();
    let width = rgba.width();
    let height = rgba.height();

    let image_1600 = resize_to_width(&rgba, 1600);
    let image_768 = resize_to_width(&image_1600, 768);
    let image_320 = resize_to_width(&image_768, 320);
    let placeholder = resize_to_width(&image_320, 24);

    Ok(EncodedPhoto {
        width,
        height,
        webp_320: encode_webp(&image_320, args.quality_320),
        webp_768: encode_webp(&image_768, args.quality_768),
        webp_1600: encode_webp(&image_1600, args.quality_1600),
        placeholder_b64: BASE64.encode(encode_webp(&placeholder, args.placeholder_quality)),
    })
}

fn resize_to_width(image: &RgbaImage, target_width: u32) -> RgbaImage {
    if image.width() <= target_width {
        return image.clone();
    }
    let height = ((u64::from(image.height()) * u64::from(target_width)
        + u64::from(image.width()) / 2)
        / u64::from(image.width()))
    .max(1) as u32;
    image::imageops::resize(image, target_width, height, FilterType::Lanczos3)
}

fn encode_webp(image: &RgbaImage, quality: f32) -> Vec<u8> {
    webp::Encoder::from_rgba(image.as_raw(), image.width(), image.height())
        .encode(quality)
        .to_vec()
}

fn exif_orientation(bytes: &[u8]) -> u32 {
    ExifReader::new()
        .read_from_container(&mut BufReader::new(Cursor::new(bytes)))
        .ok()
        .and_then(|exif| {
            exif.get_field(Tag::Orientation, In::PRIMARY)
                .and_then(|field| field.value.get_uint(0))
        })
        .unwrap_or(1)
}

fn apply_exif_orientation(image: DynamicImage, orientation: u32) -> DynamicImage {
    match orientation {
        2 => image.fliph(),
        3 => image.rotate180(),
        4 => image.flipv(),
        5 => image.rotate90().fliph(),
        6 => image.rotate90(),
        7 => image.rotate270().fliph(),
        8 => image.rotate270(),
        _ => image,
    }
}

async fn upload_webp(shared: Arc<Shared>, key: String, body: Vec<u8>) -> Result<()> {
    let _permit = shared.upload_sem.clone().acquire_owned().await?;
    shared
        .s3
        .put_object()
        .bucket(&shared.args.bucket)
        .key(key)
        .content_type("image/webp")
        .cache_control(CACHE_CONTROL)
        .body(ByteStream::from(body))
        .send()
        .await?;
    Ok(())
}

fn store_photo(
    db: &Arc<Mutex<Connection>>,
    id: &str,
    manifest_json: &str,
    archive: &str,
    path: &Path,
) -> Result<()> {
    let db = db.lock().map_err(|_| anyhow!("database lock poisoned"))?;
    db.execute(
        "INSERT INTO photos(id, manifest_json, source_archive, source_path)
         VALUES(?1, ?2, ?3, ?4)
         ON CONFLICT(id) DO NOTHING",
        params![id, manifest_json, archive, path.to_string_lossy()],
    )?;
    db.execute(
        "DELETE FROM errors WHERE source_archive = ?1 AND source_path = ?2",
        params![archive, path.to_string_lossy()],
    )?;
    Ok(())
}

fn record_quarantine(
    db: &Arc<Mutex<Connection>>,
    archive: &str,
    path: &Path,
    reason: &str,
) -> Result<()> {
    let db = db.lock().map_err(|_| anyhow!("database lock poisoned"))?;
    db.execute(
        "INSERT INTO errors(source_archive, source_path, error)
         VALUES(?1, ?2, ?3)
         ON CONFLICT(source_archive, source_path) DO UPDATE SET error=excluded.error, created_at=CURRENT_TIMESTAMP",
        params![archive, path.to_string_lossy(), reason],
    )?;
    Ok(())
}

async fn write_and_upload_manifest(shared: Arc<Shared>) -> Result<usize> {
    let manifest_path = shared
        .args
        .db
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join("index.json");
    let count = {
        let db = shared
            .db
            .lock()
            .map_err(|_| anyhow!("database lock poisoned"))?;
        let mut stmt = db.prepare("SELECT manifest_json FROM photos ORDER BY id")?;
        let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
        let file = File::create(&manifest_path)?;
        let mut writer = BufWriter::new(file);
        writer.write_all(b"[")?;
        let mut count = 0usize;
        for row in rows {
            if count > 0 {
                writer.write_all(b",")?;
            }
            writer.write_all(row?.as_bytes())?;
            count += 1;
        }
        writer.write_all(b"]\n")?;
        writer.flush()?;
        count
    };

    if !shared.args.dry_run {
        let body = tokio::fs::read(&manifest_path).await?;
        shared
            .s3
            .put_object()
            .bucket(&shared.args.bucket)
            .key(&shared.args.manifest_key)
            .content_type("application/json")
            .cache_control("public,max-age=300")
            .body(ByteStream::from(body))
            .send()
            .await?;
    }
    Ok(count)
}

fn db_counts(db: &Arc<Mutex<Connection>>) -> Result<(usize, usize, usize)> {
    let db = db.lock().map_err(|_| anyhow!("database lock poisoned"))?;
    let photos = db.query_row("SELECT count(*) FROM photos", [], |row| row.get(0))?;
    let errors = db.query_row("SELECT count(*) FROM errors", [], |row| row.get(0))?;
    let archives = db.query_row(
        "SELECT count(*) FROM archives WHERE status='done'",
        [],
        |row| row.get(0),
    )?;
    Ok((photos, errors, archives))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn object_keys_are_hash_partitioned() {
        let id = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789";
        assert_eq!(object_root("photos", id), format!("photos/ab/{id}"));
        assert_eq!(object_root("/photos/", id), format!("photos/ab/{id}"));
        assert_eq!(object_root("", id), format!("ab/{id}"));
    }

    #[test]
    fn hash_filename_is_used_as_id() {
        let id = "ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789";
        let path = PathBuf::from(format!("{id}.jpg"));
        assert_eq!(source_id(&path, b"ignored"), id.to_ascii_lowercase());
    }

    #[test]
    fn fallback_id_hashes_bytes() {
        let id = source_id(Path::new("cat.jpg"), b"cat");
        assert_eq!(id.len(), 64);
        assert_eq!(id, format!("{:x}", Sha256::digest(b"cat")));
    }

    #[test]
    fn resize_preserves_aspect_and_does_not_upscale() {
        let source = RgbaImage::new(2000, 1000);
        let resized = resize_to_width(&source, 320);
        assert_eq!(resized.dimensions(), (320, 160));
        let small = RgbaImage::new(20, 10);
        assert_eq!(resize_to_width(&small, 320).dimensions(), (20, 10));
    }
}
