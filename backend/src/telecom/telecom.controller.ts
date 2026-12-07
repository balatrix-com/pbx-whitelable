import { Controller, Post, Get, Body, UseGuards, Query, Param, Res, ForbiddenException, Header } from '@nestjs/common';
import { TelecomService } from './telecom.service';
import { JwtAuthGuard } from '../auth/guards/jwt-auth.guard';
import { RolesGuard } from '../auth/guards/roles.guard';
import { FeatureGuard } from '../auth/guards/feature.guard';
import { Roles } from '../auth/decorators/roles.decorator';
import { RequireFeature } from '../auth/decorators/feature.decorator';
import { GetUser } from '../auth/decorators/get-user.decorator';
import { Role, type User } from '@prisma/client';

class PurchaseTFNDto {
    number: string;
}

@Controller('telecom')
@UseGuards(JwtAuthGuard)
export class TelecomController {
    constructor(private readonly telecomService: TelecomService) { }

    // TFNs
    @Get('tfns/search')
    @Get('tfns/search')
    searchTFNs() {
        return this.telecomService.searchTFNs();
    }

    @Get('tfns/mine')
    listMyTFNs(@GetUser() user: User) {
        return this.telecomService.listTFNs(user.tenantId!);
    }

    @Post('tfns/purchase')
    @Roles(Role.SUPER_ADMIN)
    @UseGuards(RolesGuard)
    purchaseTFN(@GetUser() user: User, @Body() body: PurchaseTFNDto & { targetTenantId?: string }) {
        const tenantId = (user.role === Role.SUPER_ADMIN) && body.targetTenantId
            ? body.targetTenantId
            : user.tenantId!;

        return this.telecomService.purchaseTFN(tenantId, body.number);
    }

    // Extensions - Managed by ExtensionsController
    // Removed duplicate listExtensions and createExtension endpoints

    // Monitoring
    @Get('monitoring/live')
    @UseGuards(RolesGuard, FeatureGuard)
    @Roles(Role.SUPER_ADMIN, Role.ADMIN, Role.SUPPORT)
    @RequireFeature('monitor')
    @Header('Cache-Control', 'no-store')
    getMonitoring(@GetUser() user: User) {
        if (user.role === Role.SUPPORT && !user.monitoringEnabled) {
            throw new ForbiddenException('Monitoring is not enabled for your account');
        }
        if (!user.tenantId && user.role !== Role.SUPER_ADMIN) {
            throw new ForbiddenException('User is not assigned to a tenant');
        }
        return this.telecomService.getMonitoringStatus(user.role === Role.SUPER_ADMIN ? 'all' : user.tenantId!);
    }

    @Post('monitoring/purchase')
    purchaseMonitoring(@GetUser() user: User) {
        return this.telecomService.purchaseMonitoring(user.tenantId!);
    }

    // --- Call Recording Endpoints ---

    @Get('recording/status')
    getRecordingStatus(@GetUser() user: User) {
        return this.telecomService.getRecordingStatus(user.tenantId!);
    }

    @Post('recording/toggle')
    toggleRecording(@GetUser() user: User, @Body() body: { enabled: boolean }) {
        return this.telecomService.toggleRecording(user.tenantId!, body.enabled);
    }

    @Get('recordings/:callUuid/check')
    async checkRecording(@GetUser() user: User, @Param('callUuid') callUuid: string) {
        const hasRecording = await this.telecomService.checkRecording(user.tenantId!, callUuid);
        return { hasRecording };
    }

    @Get('recordings/:callUuid/play')
    async playRecording(@GetUser() user: User, @Param('callUuid') callUuid: string, @Res() res: any) {
        await this.telecomService.streamRecording(user.tenantId!, callUuid, res);
    }

    @Get('cdrs/:callUuid/transcription')
    @UseGuards(RolesGuard, FeatureGuard)
    @Roles(Role.SUPER_ADMIN, Role.ADMIN, Role.SUPPORT)
    @RequireFeature('transcription')
    getCallTranscription(
        @GetUser() user: User,
        @Param('callUuid') callUuid: string,
        @Query('tenantId') queryTenantId?: string,
    ) {
        const targetTenantId = user.role === Role.SUPER_ADMIN && queryTenantId ? queryTenantId : user.tenantId!;
        return this.telecomService.getCallTranscription(targetTenantId, callUuid);
    }

    @Post('cdrs/transcriptions/batch')
    @UseGuards(RolesGuard, FeatureGuard)
    @Roles(Role.SUPER_ADMIN, Role.ADMIN, Role.SUPPORT)
    @RequireFeature('transcription')
    getCallTranscriptionStatusesBatch(
        @GetUser() user: User,
        @Body() body: { callIds?: string[]; tenantId?: string },
    ) {
        const targetTenantId = user.role === Role.SUPER_ADMIN && body?.tenantId ? body.tenantId : user.tenantId!;
        return this.telecomService.getCallTranscriptionStatusesBatch(targetTenantId, body?.callIds || []);
    }

    // --- Interconnection Endpoints ---

    @Get('routing-options')
    getRoutingOptions(@GetUser() user: User) {
        return this.telecomService.getRoutingOptions(user.tenantId!);
    }

    @Post('tfns/:id/routing') // Using Post or Patch
    updateTFNRouting(
        @GetUser() user: User,
        @Param('id') id: string,
        @Body() body: {
            routeType?: string;
            routeTargetId?: string;
            forwardEnabled?: boolean;
            forwardNumber?: string;
        }
    ) {
        return this.telecomService.updateTFNRouting(id, user.tenantId!, body);
    }
}
