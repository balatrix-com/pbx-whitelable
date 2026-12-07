import {
    BadRequestException,
    Body,
    Controller,
    ForbiddenException,
    Get,
    NotFoundException,
    Param,
    Post,
    Req,
    Res,
    UseGuards,
} from '@nestjs/common';
import { Public } from '../auth/decorators/public.decorator';
import { PrismaService } from '../prisma/prisma.service';
import { RecordingStorageService } from '../freeswitch/recording-storage.service';
import { TranscriptionClientService } from './transcription-client.service';
import { TranscriptionInternalGuard } from './transcription-internal.guard';
import { InternalServiceGuard } from '../auth/guards/internal-service.guard';

const SAFE_TENANT_CODE_RE = /^[A-Za-z0-9_-]{1,64}$/;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function parseIsoUtc(raw?: string): Date | null {
    if (!raw) return null;
    const d = new Date(raw);
    return Number.isNaN(d.getTime()) ? null : d;
}

@Controller('internal')
export class InternalTranscriptionController {
    constructor(
        private readonly prisma: PrismaService,
        private readonly recordingStorage: RecordingStorageService,
        private readonly transcriptionClient: TranscriptionClientService,
    ) { }

    @Public()
    @UseGuards(TranscriptionInternalGuard)
    @Get('recordings/:tenantCode/:filename')
    async streamRecordingForTranscription(
        @Param('tenantCode') tenantCode: string,
        @Param('filename') filename: string,
        @Req() req: any,
        @Res() res: any,
    ) {
        const hdrTenant = typeof req.headers['x-pbx-customer-id'] === 'string'
            ? req.headers['x-pbx-customer-id'].trim()
            : '';
        if (hdrTenant && hdrTenant !== tenantCode) {
            throw new ForbiddenException('Customer header mismatch');
        }
        if (!SAFE_TENANT_CODE_RE.test(tenantCode) || !filename.toLowerCase().endsWith('.mp3')) {
            throw new BadRequestException('Invalid recording reference');
        }
        const callUuid = filename.slice(0, -4);
        if (!UUID_RE.test(callUuid)) {
            throw new BadRequestException('Invalid call UUID');
        }

        const tenant = await this.prisma.tenant.findUnique({
            where: { customerCode: tenantCode },
            include: { tenantFeatures: true },
        });
        if (!tenant || tenant.status !== 'ACTIVE' || tenant.serviceBlocked) {
            throw new ForbiddenException('Tenant is not active');
        }
        if (!tenant.tenantFeatures?.transcriptionEnabled || !tenant.tenantFeatures?.recordingEnabled) {
            throw new ForbiddenException('Call transcription is disabled for this tenant');
        }

        const exists = await this.recordingStorage.checkFileExists(tenantCode, callUuid);
        if (!exists) {
            throw new NotFoundException('Recording file not found');
        }
        await this.recordingStorage.streamAudio(tenantCode, callUuid, res);
    }

    @Public()
    @UseGuards(InternalServiceGuard)
    @Post('transcription/call-completed')
    async handleCallCompleted(
        @Body()
        body: {
            callUuid: string;
            customerCode: string;
            caller?: string;
            callee?: string;
            callerName?: string;
            calleeName?: string;
            direction?: string;
            startedAt?: string;
            answeredAt?: string;
            endedAt?: string;
            durationSec?: number;
            billsec?: number;
            expectedSizeBytes?: number;
        },
    ) {
        if (!body?.callUuid || !UUID_RE.test(body.callUuid) || !body?.customerCode || !SAFE_TENANT_CODE_RE.test(body.customerCode)) {
            throw new BadRequestException('Valid callUuid and customerCode are required');
        }

        const tenant = await this.prisma.tenant.findUnique({
            where: { customerCode: body.customerCode },
            include: { tenantFeatures: true },
        });
        if (!tenant || tenant.status !== 'ACTIVE' || tenant.serviceBlocked) {
            return { queued: false, reason: 'TENANT_INACTIVE' };
        }

        const features = tenant.tenantFeatures;
        if (!features?.recordingAllowed || !features?.recordingEnabled || !features?.transcriptionEnabled) {
            return { queued: false, reason: 'TRANSCRIPTION_DISABLED' };
        }

        // Strict forward-only guarantee: calls completed before transcriptionEnabledAt are never backfilled
        if (features.transcriptionEnabledAt) {
            const callTime = parseIsoUtc(body.endedAt) || parseIsoUtc(body.answeredAt) || parseIsoUtc(body.startedAt);
            if (callTime && callTime.getTime() < features.transcriptionEnabledAt.getTime()) {
                return { queued: false, reason: 'HISTORICAL_CALL_EXCLUDED' };
            }
        }

        const exists = await this.recordingStorage.checkFileExists(body.customerCode, body.callUuid);
        if (!exists) {
            return { queued: false, reason: 'RECORDING_FILE_NOT_FOUND' };
        }

        let agentName: string | undefined;
        const extCandidates = [body.caller, body.callee].filter((v): v is string => Boolean(v && v.trim()));
        if (extCandidates.length > 0) {
            const matchedExt = await this.prisma.extension.findFirst({
                where: { tenantId: tenant.id, extensionNumber: { in: extCandidates } },
                select: { name: true },
            });
            if (matchedExt?.name) {
                agentName = matchedExt.name;
            }
        }

        return this.transcriptionClient.submitCallJob({
            tenantCode: body.customerCode,
            callUuid: body.callUuid,
            relativePath: `${body.customerCode}/${body.callUuid}.mp3`,
            expectedSizeBytes: body.expectedSizeBytes,
            callMetadata: {
                caller: body.caller,
                callee: body.callee,
                caller_name: body.callerName,
                callee_name: body.calleeName,
                agent_name: agentName,
                company_name: tenant.name,
                direction: body.direction,
                started_at: body.startedAt,
                answered_at: body.answeredAt,
                ended_at: body.endedAt,
                duration_sec: body.durationSec,
                billsec: body.billsec,
            },
        });
    }
}
