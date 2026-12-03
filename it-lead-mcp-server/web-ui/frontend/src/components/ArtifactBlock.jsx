import React, { useState } from 'react';
import {
  Box,
  Button,
  Chip,
  IconButton,
  Link,
  Paper,
  Tooltip,
  Typography
} from '@mui/material';
import { Download as DownloadIcon, ContentCopy as CopyIcon } from '@mui/icons-material';

// "17,5 МБ (18 374 653 Б)" - human size + exact bytes, ru-RU locale,
// so an APK can be eyeballed against the store/gradle output
export const fmtArtifactSize = (n) => {
  if (typeof n !== 'number' || !isFinite(n) || n < 0) return '';
  const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
  let v = n, u = 0;
  while (v >= 1024 && u < units.length - 1) { v /= 1024; u += 1; }
  const main = u === 0
    ? String(v)
    : v.toLocaleString('ru-RU', { maximumFractionDigits: 1 });
  return `${main} ${units[u]} (${n.toLocaleString('ru-RU')} Б)`;
};

// «Артефакт» block of the task history dialog (artifact_kind=binary):
// one-tap download of the built file + sha256/size to verify integrity.
// MIUI's stock browser silently blocks direct .apk downloads, so next to the
// button there is a plain-zip link (zip_url) for phones that refuse the apk -
// only rendered when the task has one (old tasks without a zip are unchanged,
// and a deleted task hides it together with the disabled download).
// When the task was deleted the file is gone (available=false): the button
// disables but hash+size stay for comparison - per the approved mockup.
const ArtifactBlock = ({ artifact, copyText }) => {
  const [copied, setCopied] = useState(false);
  const [linkCopied, setLinkCopied] = useState(false);
  if (!artifact) return null;
  const a = artifact;
  // absolute (env-driven base) link, phone-friendly zip first: unlike the
  // relative href it survives being sent out of the proxy - to a phone
  const absUrl = a.public_zip_url || a.public_url || '';
  const onCopy = () => {
    copyText(a.sha256, 'SHA-256');
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };
  const onCopyLink = () => {
    copyText(absUrl, 'Ссылка');
    setLinkCopied(true);
    setTimeout(() => setLinkCopied(false), 1500);
  };
  return (
    <Box sx={{ mb: 2 }}>
      <Typography variant="subtitle1" gutterBottom sx={{ mt: 3 }}>Артефакт</Typography>
      <Paper variant="outlined" sx={{ p: 2, bgcolor: '#fafafa', borderColor: 'divider' }}>
        <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 2, flexWrap: 'wrap' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap' }}>
            <Button variant="contained" href={a.available ? a.url : undefined} download
                    disabled={!a.available} startIcon={<DownloadIcon />}>
              Download {a.filename}
            </Button>
            {a.zip_url && a.available !== false && (
              <Link href={a.zip_url} underline="hover"
                    title={a.zip_sha256 ? `sha256: ${a.zip_sha256}` : undefined}>
                скачать zip (для телефонов, блокирующих apk)
              </Link>
            )}
          </Box>
          <Typography variant="body2" color="textSecondary">{fmtArtifactSize(a.size)}</Typography>
        </Box>
        {a.available === false && (
          <Typography variant="caption" color="error" sx={{ display: 'block', mt: 1 }}>
            Файл недоступен: артефакты задачи удалены
          </Typography>
        )}
        {absUrl && a.available !== false && (
          <Box sx={{ mt: 1.5 }}>
            <Typography variant="caption" color="textSecondary" display="block" sx={{ mb: 0.25 }}>
              Ссылка для телефона (отправьте себе в мессенджер)
            </Typography>
            <Box sx={{ display: 'flex', alignItems: 'flex-start' }}>
              <Link href={absUrl} underline="hover"
                    sx={{ fontFamily: 'monospace', fontSize: 12, wordBreak: 'break-all', lineHeight: 1.6 }}>
                {absUrl}
              </Link>
              <Tooltip title={linkCopied ? 'Скопировано' : 'Скопировать ссылку'}
                       open={linkCopied || undefined} placement="top">
                <IconButton size="small" onClick={onCopyLink} aria-label="Скопировать ссылку"
                            sx={{ ml: 1, color: 'primary.main', flex: 'none' }}>
                  <CopyIcon fontSize="small" />
                </IconButton>
              </Tooltip>
            </Box>
          </Box>
        )}
        {a.sha256 && (
          <Box sx={{ mt: 1.5 }}>
            <Typography variant="caption" color="textSecondary" display="block" sx={{ mb: 0.25 }}>SHA-256</Typography>
            <Box sx={{ display: 'flex', alignItems: 'flex-start' }}>
              <Typography sx={{ fontFamily: 'monospace', fontSize: 12, wordBreak: 'break-all', lineHeight: 1.6 }}>
                {a.sha256}
              </Typography>
              <Tooltip title={copied ? 'Скопировано' : 'Скопировать'} open={copied || undefined} placement="top">
                <IconButton size="small" onClick={onCopy} aria-label="Скопировать"
                            sx={{ ml: 1, color: 'primary.main', flex: 'none' }}>
                  <CopyIcon fontSize="small" />
                </IconButton>
              </Tooltip>
            </Box>
          </Box>
        )}
        <Box sx={{ mt: 1.5 }}>
          <Chip label={a.kind || 'binary'} size="small" variant="outlined" />
        </Box>
      </Paper>
    </Box>
  );
};

export default ArtifactBlock;
