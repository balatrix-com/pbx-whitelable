import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { walletService } from '../services/wallet.service';
import { usageService } from '../services/usage.service';
import { useAuth } from '../context/AuthContext';

export const useWalletBalanceQuery = (targetTenantId, options = {}) => {
    const { user } = useAuth();
    const effectiveTenantId = targetTenantId || user?.tenantId;
    return useQuery({
        queryKey: ['wallet', effectiveTenantId],
        queryFn: () => walletService.getWallet(effectiveTenantId),
        enabled: !!effectiveTenantId,
        ...options,
    });
};

export const useWalletQuery = (targetTenantId) => {
    const { user } = useAuth();
    const effectiveTenantId = targetTenantId || user?.tenantId;
    const wallet = useWalletBalanceQuery(targetTenantId, { refetchOnMount: 'always' });
    const transactions = useQuery({
        queryKey: ['walletTransactions', effectiveTenantId],
        queryFn: () => walletService.getTransactions(),
        enabled: !!effectiveTenantId,
        refetchOnMount: 'always',
    });

    return {
        ...wallet,
        data: wallet.data ? { ...wallet.data, transactions: transactions.data || [] } : undefined,
        isLoading: wallet.isLoading || transactions.isLoading,
        isFetching: wallet.isFetching || transactions.isFetching,
        refetch: () => Promise.all([wallet.refetch(), transactions.refetch()]),
    };
};

export const useSubscriptionQuery = (targetTenantId, params) => {
    const { user } = useAuth();
    const effectiveTenantId = targetTenantId || user?.tenantId;
    return useQuery({
        queryKey: ['subscription', effectiveTenantId, params || {}],
        queryFn: () => walletService.getSubscription(effectiveTenantId, params || {}),
        enabled: !!effectiveTenantId,
        refetchOnMount: 'always',
    });
};

export const useCardsQuery = () => {
    const { user } = useAuth();
    return useQuery({
        queryKey: ['cards', user?.tenantId],
        queryFn: () => walletService.listCards(),
        enabled: !!user?.tenantId,
        refetchOnMount: 'always',
    });
};

export const useUsageSummaryQuery = () => {
    const { user } = useAuth();
    return useQuery({
        queryKey: ['usageSummary', user?.tenantId],
        queryFn: () => usageService.getUsageSummary().catch(() => ({ totalMinutes: 0, totalCost: 0 })),
        enabled: !!user?.tenantId,
        refetchOnMount: 'always',
    });
};

export const useServiceStateQuery = () => {
    const { user } = useAuth();
    return useQuery({
        queryKey: ['serviceState', user?.tenantId],
        queryFn: () => usageService.getServiceState().catch(() => 'SERVICE_ACTIVE'),
        enabled: !!user?.tenantId,
        refetchOnMount: 'always',
    });
};

export const useWalletActions = () => {
    const queryClient = useQueryClient();
    const { user } = useAuth();

    const refreshWallet = useCallback(() => {
        const tenantId = user?.tenantId;
        queryClient.invalidateQueries({ queryKey: ['wallet', tenantId] });
        queryClient.invalidateQueries({ queryKey: ['walletTransactions', tenantId] });
    }, [queryClient, user?.tenantId]);

    return { refreshWallet };
};
