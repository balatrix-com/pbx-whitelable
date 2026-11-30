import { useQuery } from '@tanstack/react-query';
import { useAuth } from '../context/AuthContext';
import api from '../services/api';

export const useVoicemailCapabilities = (options = {}) => {
    const { user } = useAuth();
    return useQuery({
        queryKey: ['voicemailCapabilities', user?.tenantId],
        queryFn: async () => (await api.get('/telecom/voicemail/capabilities')).data,
        enabled: !!user?.tenantId || user?.role === 'SUPER_ADMIN',
        ...options,
    });
};
