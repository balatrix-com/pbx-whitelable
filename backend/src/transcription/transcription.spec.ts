import { BadRequestException, UnauthorizedException } from '@nestjs/common';
import { createHash, createHmac, randomUUID } from 'crypto';
import { of, throwError } from 'rxjs';
import { TenantsService } from '../tenants/tenants.service';
import { TelecomService } from '../telecom/telecom.service';
import { TranscriptionInternalGuard } from './transcription-internal.guard';
import { InternalTranscriptionController } from './internal-transcription.controller';
import { TranscriptionClientService } from './transcription-client.service';

describe('Call Transcription Integration (PBX White-Label)', () => {
    const prevEnv = { ...process.env };

    beforeEach(() => {
        process.env.PBX_TRANSCRIPTION_SERVICE_SECRET = 'super-secret-transcription-key-32bytes!!';
        process.env.CALL_TRANSCRIPTION_API_URL = 'https://transcribe.example.internal';
        process.env.PBX_SERVER_ID = 'PBX-124';
        process.env.CALL_TRANSCRIPTION_API_KEY_ID = 'srv_pbx-124_key';
        process.env.CALL_TRANSCRIPTION_API_SECRET = 'pbx-124-inbound-secret-hex-value';
    });

    afterEach(() => {
        process.env = { ...prevEnv };
    });

    it('rejects enabling transcription when Call Recording is not active', async () => {
        const prisma: any = {
            tenant: {
                findUnique: jest.fn().mockResolvedValue({
                    id: 't-1',
                    customerCode: 'U1010',
                    name: 'Tenant U1010',
                    tenantFeatures: { recordingAllowed: true, recordingEnabled: false, transcriptionEnabled: false },
                }),
            },
            tenantFeature: { upsert: jest.fn() },
        };
        const service = new TenantsService(
            prisma,
            { syncAllDialplans: jest.fn() } as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
        );

        await expect(
            service.updateTenantFeatures('t-1', { transcriptionEnabled: true }),
        ).rejects.toThrow(BadRequestException);
        expect(prisma.tenantFeature.upsert).not.toHaveBeenCalled();
    });

    it('cascades transcription OFF and syncs stop when recordingAllowed is disabled', async () => {
        const upsertResult = {
            tenantId: 't-1',
            recordingAllowed: false,
            recordingEnabled: false,
            transcriptionEnabled: false,
            transcriptionEnabledAt: null,
            transcriptionLanguage: null,
        };
        const prisma: any = {
            tenant: {
                findUnique: jest.fn().mockResolvedValue({
                    id: 't-1',
                    customerCode: 'U1010',
                    name: 'Tenant U1010',
                    tenantFeatures: { recordingAllowed: true, recordingEnabled: true, transcriptionEnabled: true },
                }),
            },
            tenantFeature: { upsert: jest.fn().mockResolvedValue(upsertResult) },
            extension: { updateMany: jest.fn().mockResolvedValue({ count: 2 }) },
        };
        const syncTenantFeature = jest.fn().mockResolvedValue(true);
        const service = new TenantsService(
            prisma,
            { syncAllDialplans: jest.fn().mockResolvedValue(undefined) } as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            { syncTenantFeature } as any,
        );

        await service.updateTenantFeatures('t-1', { recordingAllowed: false });
        expect(syncTenantFeature).toHaveBeenCalledWith(
            't-1',
            'U1010',
            expect.objectContaining({ transcriptionEnabled: false }),
        );
    });

    it('cascades transcription OFF when tenant toggles recording OFF in TelecomService', async () => {
        const prisma: any = {
            tenantFeature: {
                findUnique: jest.fn().mockResolvedValue({
                    tenantId: 't-1',
                    recordingAllowed: true,
                    recordingEnabled: true,
                    transcriptionEnabled: true,
                }),
                update: jest.fn().mockResolvedValue({ recordingEnabled: false, transcriptionEnabled: false }),
            },
            extension: { updateMany: jest.fn().mockResolvedValue({ count: 1 }) },
            tenant: { findUnique: jest.fn().mockResolvedValue({ id: 't-1', customerCode: 'U1010', name: 'Org' }) },
        };
        const syncTenantFeature = jest.fn().mockResolvedValue(true);
        const telecom = new TelecomService(
            prisma,
            {} as any,
            {} as any,
            { syncAllDialplans: jest.fn().mockResolvedValue(undefined) } as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            {} as any,
            { syncTenantFeature } as any,
        );

        await telecom.toggleRecording('t-1', false);
        expect(prisma.tenantFeature.update).toHaveBeenCalledWith(
            expect.objectContaining({
                data: expect.objectContaining({ recordingEnabled: false, transcriptionEnabled: false }),
            }),
        );
        expect(syncTenantFeature).toHaveBeenCalledWith('t-1', 'U1010', expect.objectContaining({ transcriptionEnabled: false }));
    });

    it('TranscriptionInternalGuard verifies HMAC signature and blocks nonce replays', async () => {
        const seen = new Set<string>();
        const redis = {
            isOpen: true,
            set: jest.fn(async (key: string) => {
                if (seen.has(key)) return null;
                seen.add(key);
                return 'OK';
            }),
        };
        const guard = new TranscriptionInternalGuard(redis);
        const ts = String(Date.now());
        const nonce = randomUUID();
        const origUrl = '/api/internal/recordings/U1010/11111111-1111-4111-8111-111111111111.mp3';
        const digest = createHash('sha256').update(Buffer.alloc(0)).digest('hex');
        const sig = createHmac('sha256', process.env.PBX_TRANSCRIPTION_SERVICE_SECRET!)
            .update(`GET\n${origUrl}\n${ts}\n${nonce}\n${digest}\nU1010\n`)
            .digest('hex');

        const ctx: any = {
            switchToHttp: () => ({
                getRequest: () => ({
                    method: 'GET',
                    originalUrl: origUrl,
                    headers: {
                        'x-pbx-service-time': ts,
                        'x-pbx-service-nonce': nonce,
                        'x-pbx-service-signature': sig,
                        'x-pbx-customer-id': 'U1010',
                    },
                }),
            }),
        };

        await expect(guard.canActivate(ctx)).resolves.toBe(true);
        await expect(guard.canActivate(ctx)).rejects.toThrow(UnauthorizedException);
    });

    it('excludes pre-activation historical calls while queuing forward-only Call #51+', async () => {
        const t0 = new Date('2026-12-07T10:00:00.000Z');
        const prisma: any = {
            tenant: {
                findUnique: jest.fn().mockResolvedValue({
                    id: 't-1',
                    name: 'Balatrix Org',
                    customerCode: 'U1010',
                    status: 'ACTIVE',
                    serviceBlocked: false,
                    tenantFeatures: {
                        recordingAllowed: true,
                        recordingEnabled: true,
                        transcriptionEnabled: true,
                        transcriptionEnabledAt: t0,
                    },
                }),
            },
            extension: { findFirst: jest.fn().mockResolvedValue({ name: 'Dhruv' }) },
        };
        const recordingStorage: any = { checkFileExists: jest.fn().mockResolvedValue(true) };
        const submitCallJob = jest.fn().mockResolvedValue({ queued: true, status: 'QUEUED' });
        const controller = new InternalTranscriptionController(prisma, recordingStorage, { submitCallJob } as any);

        const oldRes = await controller.handleCallCompleted({
            callUuid: '11111111-1111-4111-8111-111111111111',
            customerCode: 'U1010',
            endedAt: '2026-12-07T09:50:00.000Z',
        });
        expect(oldRes).toEqual({ queued: false, reason: 'HISTORICAL_CALL_EXCLUDED' });
        expect(submitCallJob).not.toHaveBeenCalled();

        const newRes = await controller.handleCallCompleted({
            callUuid: '22222222-2222-4222-8222-222222222222',
            customerCode: 'U1010',
            caller: '1001',
            callee: '+919876543210',
            endedAt: '2026-12-07T10:01:00.000Z',
        });
        expect(newRes).toEqual({ queued: true, status: 'QUEUED' });
        expect(submitCallJob).toHaveBeenCalledWith(
            expect.objectContaining({
                tenantCode: 'U1010',
                relativePath: 'U1010/22222222-2222-4222-8222-222222222222.mp3',
                callMetadata: expect.objectContaining({ agent_name: 'Dhruv', company_name: 'Balatrix Org' }),
            }),
        );
    });

    it('signs outbound requests with canonical HMAC headers matching call-transcription server_auth', () => {
        const client = new TranscriptionClientService({} as any, {} as any);
        const body = Buffer.from(JSON.stringify({ hello: 'world' }), 'utf-8');
        const hdrs = client.buildPbxSignedHeaders('POST', '/api/v1/transcriptions/jobs', body);
        expect(hdrs['X-Server-Id']).toBe('PBX-124');
        expect(hdrs['X-Server-Key-Id']).toBe('srv_pbx-124_key');
        expect(hdrs['X-Signature']).toMatch(/^[0-9a-f]{64}$/);
    });

    it('marks network errors and 503 outages as retryable so sub-billing queues RETRY cleanly', async () => {
        const httpNetErr: any = {
            post: jest.fn(() => throwError(() => Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:8100'), { code: 'ECONNREFUSED' }))),
        };
        const netClient = new TranscriptionClientService(httpNetErr, {} as any);
        const netRes = await netClient.submitCallJob({
            tenantCode: 'U1009',
            callUuid: '33333333-3333-4333-8333-333333333333',
            relativePath: 'U1009/33333333-3333-4333-8333-333333333333.mp3',
            callMetadata: {},
        });
        expect(netRes).toEqual(
            expect.objectContaining({
                queued: false,
                retryable: true,
                status: 'ERROR',
                reason: 'TRANSCRIPTION_SERVICE_UNAVAILABLE',
            }),
        );

        const http403: any = {
            post: jest.fn(() => throwError(() => ({ response: { status: 403, data: { detail: 'Tenant disabled' } } }))),
        };
        const rejClient = new TranscriptionClientService(http403, {} as any);
        const rejRes = await rejClient.submitCallJob({
            tenantCode: 'U1009',
            callUuid: '44444444-4444-4444-8444-444444444444',
            relativePath: 'U1009/44444444-4444-4444-8444-444444444444.mp3',
            callMetadata: {},
        });
        expect(rejRes).toEqual(
            expect.objectContaining({
                queued: false,
                retryable: false,
                status: 'REJECTED',
                reason: 'TRANSCRIPTION_DISABLED',
            }),
        );

        const httpOk: any = { post: jest.fn(() => of({ data: { queued: true, duplicate: false, status: 'QUEUED' } })) };
        const okClient = new TranscriptionClientService(httpOk, {} as any);
        const okRes = await okClient.submitCallJob({
            tenantCode: 'U1009',
            callUuid: '55555555-5555-4555-8555-555555555555',
            relativePath: 'U1009/55555555-5555-4555-8555-555555555555.mp3',
            callMetadata: {},
        });
        expect(okRes).toEqual({ queued: true, duplicate: false, status: 'QUEUED' });
    });
});
