import React from 'react';
import { Box, Button, Link, Typography } from '@mui/material';
import { Download as DownloadIcon } from '@mui/icons-material';

// «Артефакт» block of the task detail dialog (artifact_kind=binary):
// one-tap download of the built file + the phone-friendly .zip sibling right
// next to it. MIUI's stock browser silently blocks direct .apk downloads,
// while a plain zip downloads fine - so the zip link uses artifact_zip_url
// and only appears when the task has one (old tasks without a zip are
// unchanged: no link, no error).
const ArtifactBlock = ({ task }) => {
  const url = task?.artifact_url;
  const zipUrl = task?.artifact_zip_url;
  if (!url && !zipUrl) return null;
  const name = task?.artifact_name
    || (url || zipUrl || '').split('/').pop()
    || 'artifact';
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="subtitle2" gutterBottom>Артефакт</Typography>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
        {url && (
          <Button variant="contained" size="small" component="a" href={url}
                  download={name} startIcon={<DownloadIcon />}>
            Скачать {name}
          </Button>
        )}
        {zipUrl && (
          <Link href={zipUrl} underline="hover"
                title={task?.artifact_zip_sha256 ? `sha256: ${task.artifact_zip_sha256}` : undefined}>
            скачать zip (для телефонов, блокирующих apk)
          </Link>
        )}
      </Box>
    </Box>
  );
};

export default ArtifactBlock;
