import { Injectable, Logger } from '@nestjs/common';
import { HttpService } from '@nestjs/axios';
import { createHash, createHmac, randomUUID } from 'crypto';
import { firstValueFrom } from 'rxjs';
import { PrismaService } from '../prisma/prisma.service';

export interface SyncTenantFeatureInput {
    transcriptionEnabled: boolean;
    enabledSince?: Date | null;
    tenantName?: string | null;
    languageHint?: string | null;
}

export interface SubmitTranscriptionJobInput {
    tenantCode: string;
    callUuid: string;
    relativePath: string;
    expectedSizeBytes?: number;
    callMetadata: Record<string, any>;
}

@Injectable()
export class TranscriptionClientService {
    private readonly logger = new Logger(TranscriptionClientService.name);

    constructor(
        private readonly http: HttpService,
        private readonly prisma: PrismaService,
    ) { }

    get baseUrl(): string {
        return (process.env.CALL_TRANSCRIPTION_API_URL || '').trim().replace(/\/+$/, '');
    }

    get serverId(): string {
        return (process.env.PBX_SERVER_ID || '').trim();
    }

    get apiKeyId(): string {
        return (process.env.CALL_TRANSCRIPTION_API_KEY_ID || '').trim();
    }

    get apiSecret(): string {
        return (process.env.CALL_TRANSCRIPTION_API_SECRET || '').trim();
    }

    get timeoutMs(): number {
        return Math.max(1000, parseInt(process.env.CALL_TRANSCRIPTION_TIMEOUT_MS || '8000', 10) || 8000);
    }

    isConfigured(): boolean {
        return Boolean(this.baseUrl && this.serverId && this.apiKeyId && this.apiSecret);
    }

    buildPbxSignedHeaders(method: string, pathWithQuery: string, body: Buffer = Buffer.alloc(0)): Record<string, string> {
        const timestampMs = String(Date.now());
        const nonce = randomUUID();
        const bodyDigest = createHash('sha256').update(body).digest('hex');
        const canonical = `${method.toUpperCase()}\n${pathWithQuery}\n${timestampMs}\n${nonce}\n${bodyDigest}`;
        const sig = createHmac('sha256', this.apiSecret).update(canonical).digest('hex');

        return {
            'X-Server-Id': this.serverId,
            'X-Server-Key-Id': this.apiKeyId,
            'X-Timestamp': timestampMs,
            'X-Nonce': nonce,
            'X-Signature': sig,
        };
    }

    async syncTenantFeature(tenantId: string, customerCode: string | null | undefined, input: SyncTenantFeatureInput): Promise<boolean> {
        if (!customerCode) {
            return false;
        }
        if (!this.isConfigured()) {
            this.logger.warn(`Transcription API not configured — marking ${customerCode} sync as PENDING`);
            await this.prisma.tenantFeature.updateMany({
                where: { tenantId },
                data: {
                    transcriptionSyncStatus: 'PENDING',
                    transcriptionSyncError: 'CALL_TRANSCRIPTION_API_URL / credentials not configured',
                },
            });
            return false;
        }

        const path = `/api/v1/transcriptions/tenants/${encodeURIComponent(customerCode)}/feature`;
        const payload = {
            transcription_enabled: Boolean(input.transcriptionEnabled),
            enabled_since: input.enabledSince ? input.enabledSince.toISOString() : null,
            tenant_name: input.tenantName || null,
            language_hint: input.languageHint || null,
            cancel_queued: true,
        };
        const bodyBuf = Buffer.from(JSON.stringify(payload), 'utf-8');
        const headers = {
            ...this.buildPbxSignedHeaders('PUT', path, bodyBuf),
            'Content-Type': 'application/json',
        };

        try {
            await firstValueFrom(
                this.http.put(`${this.baseUrl}${path}`, bodyBuf, { headers, timeout: this.timeoutMs }),
            );
            await this.prisma.tenantFeature.updateMany({
                where: { tenantId },
                data: {
                    transcriptionSyncStatus: 'SYNCED',
                    transcriptionSyncedAt: new Date(),
                    transcriptionSyncError: null,
                },
            });
            return true;
        } catch (err: any) {
            const msg = err?.response?.data?.detail || err?.message || 'Sync error';
            this.logger.warn(`Failed syncing transcription toggle for ${customerCode} (${this.serverId}): ${msg}`);
            await this.prisma.tenantFeature.updateMany({
                where: { tenantId },
                data: {
                    transcriptionSyncStatus: 'FAILED',
                    transcriptionSyncError: String(msg).slice(0, 500),
                },
            });
            return false;
        }
    }

    async submitCallJob(input: SubmitTranscriptionJobInput): Promise<{
        queued: boolean;
        duplicate?: boolean;
        retryable?: boolean;
        status?: string;
        reason?: string;
        detail?: string;
    }> {
        if (!this.isConfigured()) {
            this.logger.warn(`Skipping transcription job submit for ${input.tenantCode}/${input.callUuid}: integration unconfigured`);
            return { queued: false, retryable: false, status: 'UNCONFIGURED', reason: 'UNCONFIGURED' };
        }

        const path = '/api/v1/transcriptions/jobs';
        const scheme = (process.env.CALL_TRANSCRIPTION_RECORDING_SCHEME || 'https_internal').trim();
        const idempotencyKey = `${this.serverId}:${input.tenantCode}:${input.callUuid}:${input.callUuid}`;
        const payload = {
            server_id: this.serverId,
            tenant_id: input.tenantCode,
            call_id: input.callUuid,
            recording_id: input.callUuid,
            recording_ref: {
                scheme: scheme === 'sftp' ? 'sftp' : 'https_internal',
                relative_path: input.relativePath,
                ...(input.expectedSizeBytes && input.expectedSizeBytes > 0
                    ? { expected_size_bytes: input.expectedSizeBytes }
                    : {}),
            },
            call_metadata: input.callMetadata,
            idempotency_key: idempotencyKey,
        };
        const bodyBuf = Buffer.from(JSON.stringify(payload), 'utf-8');
        const headers = {
            ...this.buildPbxSignedHeaders('POST', path, bodyBuf),
            'Content-Type': 'application/json',
            'Idempotency-Key': idempotencyKey,
        };

        try {
            const resp = await firstValueFrom(
                this.http.post(`${this.baseUrl}${path}`, bodyBuf, { headers, timeout: this.timeoutMs }),
            );
            return {
                queued: true,
                duplicate: Boolean(resp.data?.duplicate),
                status: resp.data?.status,
            };
        } catch (err: any) {
            const code = err?.response?.status;
            const detail = err?.response?.data?.detail || err?.message;
            const retryable = !code || code >= 500 || code === 429 || code === 408;
            this.logger.warn(
                `Transcription submit failed for ${input.tenantCode}/${input.callUuid} (HTTP ${code || 'NET'}, retryable=${retryable}): ${detail}`,
            );
            return {
                queued: false,
                retryable,
                status: code === 403 ? 'REJECTED' : 'ERROR',
                reason: retryable
                    ? 'TRANSCRIPTION_SERVICE_UNAVAILABLE'
                    : (code === 403 ? 'TRANSCRIPTION_DISABLED' : 'SUBMIT_REJECTED'),
                detail: String(detail || 'Submit error').slice(0, 200),
            };
        }
    }

    async getCallTranscription(customerCode: string, callUuid: string): Promise<any | null> {
        if (!this.isConfigured() || !customerCode) {
            return null;
        }
        const path = `/api/v1/transcriptions/tenants/${encodeURIComponent(customerCode)}/calls/${encodeURIComponent(callUuid)}`;
        const headers = this.buildPbxSignedHeaders('GET', path, Buffer.alloc(0));
        try {
            const resp = await firstValueFrom(
                this.http.get(`${this.baseUrl}${path}`, { headers, timeout: this.timeoutMs }),
            );
            return resp.data;
        } catch (err: any) {
            if (err?.response?.status !== 404) {
                this.logger.warn(`Failed fetching transcription ${customerCode}/${callUuid}: ${err?.message}`);
            }
            return null;
        }
    }

    async getCallTranscriptionStatusesBatch(customerCode: string, callIds: string[]): Promise<Record<string, any>> {
        if (!this.isConfigured() || !customerCode || callIds.length === 0) {
            return {};
        }
        const path = `/api/v1/transcriptions/tenants/${encodeURIComponent(customerCode)}/calls/status-batch`;
        const bodyBuf = Buffer.from(JSON.stringify({ call_ids: callIds.slice(0, 200) }), 'utf-8');
        const headers = {
            ...this.buildPbxSignedHeaders('POST', path, bodyBuf),
            'Content-Type': 'application/json',
        };
        try {
            const resp = await firstValueFrom(
                this.http.post(`${this.baseUrl}${path}`, bodyBuf, { headers, timeout: this.timeoutMs }),
            );
            return resp.data?.statuses || {};
        } catch (err: any) {
            this.logger.warn(`Failed batch transcription status fetch for ${customerCode}: ${err?.message}`);
            return {};
        }
    }
}
