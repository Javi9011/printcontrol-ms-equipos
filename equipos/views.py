import requests
from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import viewsets, status, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from .permissions import IsAdministrador
from .models import Equipo, Toner, LecturaContador, CambioToner, EstadoEquipo
from .serializers import (
    EquipoListSerializer,
    EquipoWriteSerializer,
    TonerSerializer,
    LecturaContadorSerializer,
    LecturaConToneresSerializer,
    CambioTonerSerializer,
    ResumenEquipoSerializer,
)


@extend_schema_view(
    list=extend_schema(summary='Listar equipos'),
    retrieve=extend_schema(summary='Detalle de un equipo'),
    create=extend_schema(summary='Crear equipo'),
    update=extend_schema(summary='Actualizar equipo'),
    partial_update=extend_schema(summary='Actualizar parcialmente'),
    destroy=extend_schema(summary='Eliminar equipo'),
)
class EquipoViewSet(viewsets.ModelViewSet):
    """
    CRUD completo de equipos de impresión.
    """
    queryset = Equipo.objects.prefetch_related('toners', 'lecturas').all()
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['tipo', 'estado', 'cliente_id', 'contrato_id']
    search_fields = ['nombre', 'marca', 'modelo', 'numero_serie', 'ubicacion']
    ordering_fields = ['nombre', 'creado_en', 'cuota_mensual']
    ordering = ['nombre']
    # En dev sin auth; en prod cambiar a IsAuthenticated
    permission_classes = [AllowAny]
    def get_permissions(self):
        if self.action == 'destroy':
            return [IsAdministrador()]

        return [permission() for permission in self.permission_classes]

    def get_serializer_class(self):
        if self.action in ('create', 'update', 'partial_update'):
            return EquipoWriteSerializer
        return EquipoListSerializer

    def obtener_headers(self):
        headers = {}
        auth_header = self.request.headers.get('Authorization')

        if auth_header:
            headers['Authorization'] = auth_header

        return headers


    
    def crear_arrendamiento(self, equipo, contrato_id):
        base_url = (
            getattr(settings, 'MS_CLIENTES_URL', '') or ''
        ).rstrip('/')

        if not base_url:
            return False

        data = {
            'contrato': contrato_id,
            'equipo_id': equipo.id,
            'equipo_nombre': equipo.nombre,
            'equipo_serial': equipo.numero_serie,
            'estado': 'ACTIVO',
            'cuota_mensual_ciclos': equipo.cuota_mensual,
            'ubicacion': equipo.ubicacion or '',
        }

        try:
            response = requests.post(
                f'{base_url}/api/v1/arrendamientos/',
                json=data,
                headers=self.obtener_headers(),
                timeout=15
            )
            response.raise_for_status()
            return True

        except requests.RequestException:
            return False


    
    def eliminar_arrendamiento(self, equipo):
        base_url = (
            getattr(settings, 'MS_CLIENTES_URL', '') or ''
        ).rstrip('/')

        if not base_url:
            return False

        try:
            response = requests.delete(
                f'{base_url}/api/v1/arrendamientos/por-equipo/{equipo.id}/',
                headers=self.obtener_headers(),
                timeout=15
            )

            # El arrendamiento ya no existe: operación idempotente.
            if response.status_code == 404:
                return True

            response.raise_for_status()
            return True

        except requests.RequestException:
            return False


    def destroy(self, request, *args, **kwargs):
        """
        Elimina el arrendamiento si existe y después elimina
        el equipo local. Los equipos BACKUP no tienen arrendamiento.
        """
        equipo = self.get_object()

        # Los equipos BACKUP solo se eliminan localmente.
        if equipo.estado != EstadoEquipo.BACKUP:
            if not self.eliminar_arrendamiento(equipo):
                return Response(
                    {
                        'detail': (
                            'No se pudo eliminar el arrendamiento '
                            'en ms-clientes. El equipo no fue eliminado.'
                        )
                    },
                    status=status.HTTP_502_BAD_GATEWAY
                )

        self.perform_destroy(equipo)

        return Response(status=status.HTTP_204_NO_CONTENT)


    def validar_cliente_contrato(self, cliente_id, contrato_id):
        """Verifica que el cliente exista y que el contrato le pertenezca y esté activo y vigente."""
        base_url = (getattr(settings, 'MS_CLIENTES_URL', '') or '').rstrip('/')

        if not base_url:
            return False, 'No está configurada la URL del microservicio Clientes.'
        headers = {}

        auth_header = self.request.headers.get('Authorization')

        if auth_header:
            headers['Authorization'] = auth_header

        try:
            cliente_response = requests.get(
                f'{base_url}/api/v1/clientes/{cliente_id}/',
                headers=headers,
                timeout=10
            )

            if cliente_response.status_code == 404:
                return False, 'El cliente seleccionado no existe.'

            cliente_response.raise_for_status()

            contrato_response = requests.get(
                f'{base_url}/api/v1/contratos/{contrato_id}/',
                headers=headers,
                timeout=10
            )

            if contrato_response.status_code == 404:
                return False, 'El contrato seleccionado no existe.'

            contrato_response.raise_for_status()

            contrato = contrato_response.json()

            if contrato.get('cliente') != cliente_id:
                return False, 'El contrato no pertenece al cliente seleccionado.'

            if contrato.get('estado') != 'ACTIVO' or not contrato.get('esta_vigente'):
                return False, 'El contrato debe estar activo y vigente.'

            return True, contrato

        except requests.RequestException:
            return False, 'No fue posible verificar el cliente y contrato. Intenta nuevamente.'
    
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        cliente_id = serializer.validated_data.get('cliente_id')
        contrato_id = serializer.validated_data.get('contrato_id')
        estado = serializer.validated_data.get(
            'estado',
            EstadoEquipo.ACTIVO
        )

        # BACKUP: se crea sin cliente, contrato ni arrendamiento.
        if estado == EstadoEquipo.BACKUP:
            equipo = serializer.save(
                cliente_id=None,
                contrato_id=None
            )

            data = EquipoListSerializer(equipo).data
            headers = self.get_success_headers(data)

            return Response(
                data,
                status=status.HTTP_201_CREATED,
                headers=headers
            )

        # Equipos operativos: requieren cliente y contrato.
        if not cliente_id or not contrato_id:
            return Response(
                {'detail': 'Debes seleccionar un cliente y un contrato.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validar cliente y contrato en ms-clientes.
        valido, resultado = self.validar_cliente_contrato(
            cliente_id,
            contrato_id
        )

        if not valido:
            return Response(
                {'detail': resultado},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Crear equipo localmente.
        equipo = serializer.save()

        # Crear arrendamiento en ms-clientes.
        base_url = (
            getattr(settings, 'MS_CLIENTES_URL', '') or ''
        ).rstrip('/')

        if not base_url:
            equipo.delete()
            return Response(
                {'detail': 'No está configurada la URL del microservicio Clientes.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        headers = {}
        auth_header = request.headers.get('Authorization')

        if auth_header:
            headers['Authorization'] = auth_header

        arrendamiento_data = {
            'contrato': contrato_id,
            'equipo_id': equipo.id,
            'equipo_nombre': equipo.nombre,
            'equipo_serial': equipo.numero_serie,
            'estado': 'ACTIVO',
            'cuota_mensual_ciclos': equipo.cuota_mensual,
            'ubicacion': equipo.ubicacion or '',
        }

        try:
            response = requests.post(
                f'{base_url}/api/v1/arrendamientos/',
                json=arrendamiento_data,
                headers=headers,
                timeout=15
            )
            response.raise_for_status()

        except requests.RequestException:
            equipo.delete()

            return Response(
                {
                    'detail': (
                        'No se pudo registrar el arrendamiento en el '
                        'microservicio Clientes. El equipo no fue creado.'
                    )
                },
                status=status.HTTP_502_BAD_GATEWAY
            )

        data = EquipoListSerializer(equipo).data
        headers = self.get_success_headers(data)

        return Response(
            data,
            status=status.HTTP_201_CREATED,
            headers=headers
        )


    
    def update(self, request, *args, **kwargs):
        equipo = self.get_object()

        estado_anterior = equipo.estado
        cliente_anterior = equipo.cliente_id
        contrato_anterior = equipo.contrato_id

        serializer = self.get_serializer(
            equipo,
            data=request.data,
            partial=kwargs.pop('partial', False)
        )
        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        nuevo_estado = datos.get('estado', equipo.estado)
        nuevo_cliente = datos.get('cliente_id', equipo.cliente_id)
        nuevo_contrato = datos.get('contrato_id', equipo.contrato_id)

        # ACTIVO -> BACKUP
        if (
            estado_anterior != EstadoEquipo.BACKUP
            and nuevo_estado == EstadoEquipo.BACKUP
        ):
            if not self.eliminar_arrendamiento(equipo):
                return Response(
                    {'detail': 'No se pudo eliminar el arrendamiento anterior.'},
                    status=status.HTTP_502_BAD_GATEWAY
                )

            try:
                equipo = serializer.save(
                    cliente_id=None,
                    contrato_id=None
                )
            except Exception:
                self.crear_arrendamiento(equipo, contrato_anterior)
                raise

        # BACKUP -> ACTIVO
        elif (
            estado_anterior == EstadoEquipo.BACKUP
            and nuevo_estado == EstadoEquipo.ACTIVO
        ):
            valido, resultado = self.validar_cliente_contrato(
                nuevo_cliente,
                nuevo_contrato
            )

            if not valido:
                return Response(
                    {'detail': resultado},
                    status=status.HTTP_400_BAD_REQUEST
                )

            base_url = (
                getattr(settings, 'MS_CLIENTES_URL', '') or ''
            ).rstrip('/')

            if not base_url:
                return Response(
                    {'detail': 'No está configurada la URL del microservicio Clientes.'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE
                )

            data_arrendamiento = {
                'contrato': nuevo_contrato,
                'equipo_id': equipo.id,
                'equipo_nombre': datos.get('nombre', equipo.nombre),
                'equipo_serial': datos.get('numero_serie', equipo.numero_serie),
                'estado': 'ACTIVO',
                'cuota_mensual_ciclos': datos.get(
                    'cuota_mensual', equipo.cuota_mensual
                ),
                'ubicacion': datos.get('ubicacion', equipo.ubicacion) or '',
            }

            try:
                response = requests.post(
                    f'{base_url}/api/v1/arrendamientos/',
                    json=data_arrendamiento,
                    headers=self.obtener_headers(),
                    timeout=15
                )
                response.raise_for_status()
            except requests.RequestException:
                return Response(
                    {'detail': 'No se pudo crear el arrendamiento. El equipo continúa en BACKUP.'},
                    status=status.HTTP_502_BAD_GATEWAY
                )

            try:
                equipo = serializer.save()
            except Exception:
                self.eliminar_arrendamiento(equipo)
                raise

        # ACTIVO -> ACTIVO: cambio de cliente o contrato
        elif (
            estado_anterior == EstadoEquipo.ACTIVO
            and nuevo_estado == EstadoEquipo.ACTIVO
            and (
                cliente_anterior != nuevo_cliente
                or contrato_anterior != nuevo_contrato
            )
        ):
            valido, resultado = self.validar_cliente_contrato(
                nuevo_cliente,
                nuevo_contrato
            )

            if not valido:
                return Response(
                    {'detail': resultado},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if not self.eliminar_arrendamiento(equipo):
                return Response(
                    {'detail': 'No se pudo eliminar el arrendamiento anterior.'},
                    status=status.HTTP_502_BAD_GATEWAY
                )

            try:
                equipo = serializer.save()
            except Exception:
                self.crear_arrendamiento(equipo, contrato_anterior)
                raise

            if not self.crear_arrendamiento(equipo, nuevo_contrato):
                # Restaurar los datos anteriores en la base local.
                equipo.estado = estado_anterior
                equipo.cliente_id = cliente_anterior
                equipo.contrato_id = contrato_anterior
                equipo.save()

                self.crear_arrendamiento(equipo, contrato_anterior)

                return Response(
                    {'detail': 'No se pudo crear el nuevo arrendamiento. Se intentó restaurar la asignación anterior.'},
                    status=status.HTTP_502_BAD_GATEWAY
                )

        else:
            equipo = serializer.save()

        return Response(EquipoListSerializer(equipo).data)


    @extend_schema(
            summary='Resumen / dashboard',
            responses={200: ResumenEquipoSerializer},
        )
    @action(detail=False, methods=['get'], url_path='resumen')

    def resumen(self, request):
        """Métricas agregadas para el dashboard del frontend."""

        equipos = Equipo.objects.prefetch_related(
            'toners', 'lecturas'
        ).all()

        alertas_toner = 0
        alertas_criticas = 0
        equipos_cuota = 0

        for eq in equipos:

            # Los equipos BACKUP no generan alertas operativas.
            if eq.estado == EstadoEquipo.BACKUP:
                continue

            for t in eq.toners.all():
                if t.requiere_cambio:
                    alertas_toner += 1

                    if t.nivel == 'CRITICO':
                        alertas_criticas += 1

            delta = eq.ciclos_ultimo_mes

            if delta is not None and delta > eq.cuota_mensual:
                equipos_cuota += 1

        data = {
            # Incluye también los equipos BACKUP.
            'total_equipos': equipos.count(),

            'equipos_activos': equipos.filter(
                estado=EstadoEquipo.ACTIVO
            ).count(),

            'alertas_toner': alertas_toner,
            'alertas_criticas': alertas_criticas,
            'equipos_con_cuota_excedida': equipos_cuota,
        }

        return Response(ResumenEquipoSerializer(data).data)

    @extend_schema(
        summary='Registrar lectura mensual + actualizar tóneres',
        request=LecturaConToneresSerializer,
        responses={201: LecturaContadorSerializer},
    )
    @action(detail=True, methods=['post'], url_path='lecturas')
    @transaction.atomic
    def registrar_lectura(self, request, pk=None):
        """
        Registra la lectura del contador general y los contadores
        independientes por color. También actualiza los niveles de tóner.
        """
        equipo = self.get_object()
        # Los equipos BACKUP no pueden registrar lecturas operativas.
        if equipo.estado == EstadoEquipo.BACKUP:
            return Response(
                {
                    'detail': 'No se pueden registrar lecturas para equipos BACKUP sin asignación.'
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = LecturaConToneresSerializer(
            data=request.data,
            context={'equipo': equipo}
        )
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        # Crear lectura con contador general y contadores por color
        lectura = LecturaContador.objects.create(
            equipo=equipo,
            fecha=vd['fecha'],
            contador=vd['contador'],
            contador_k=vd.get('contador_k'),
            contador_color=vd.get('contador_color'),
            notas=vd.get('notas', ''),
            registrado_por=vd.get('registrado_por', ''),
        )

        # Actualizar tóneres si vienen en el payload
        for toner_data in vd.get('toners', []):
            try:
                toner = equipo.toners.get(canal=toner_data['canal'])
                toner.paginas_restantes = toner_data['paginas_restantes']
                toner.save(update_fields=['paginas_restantes', 'actualizado_en'])
            except Toner.DoesNotExist:
                pass

        return Response(
            LecturaContadorSerializer(lectura).data,
            status=status.HTTP_201_CREATED
        )
        

    @extend_schema(summary='Historial de lecturas de un equipo')
    @action(detail=True, methods=['get'], url_path='historial-lecturas')
    def historial_lecturas(self, request, pk=None):
        equipo = self.get_object()
        lecturas = equipo.lecturas.order_by('-fecha')
        serializer = LecturaContadorSerializer(lecturas, many=True)
        return Response(serializer.data)

    @extend_schema(summary='Estado de tóneres de un equipo')
    @action(detail=True, methods=['get'], url_path='toners')
    def toners_equipo(self, request, pk=None):
        equipo = self.get_object()
        serializer = TonerSerializer(equipo.toners.all(), many=True)
        return Response(serializer.data)

    @extend_schema(summary='Alertas de tóner de todos los equipos')
    @action(detail=False, methods=['get'], url_path='alertas-toner')
    def alertas_toner(self, request):
        """Devuelve todos los tóneres que requieren cambio o están bajos."""
        toners_alerta = (
            Toner.objects
            .select_related('equipo')
            .exclude(equipo__estado=EstadoEquipo.BACKUP)
        )
        resultado = [
            {
                'equipo_id': t.equipo.id,
                'equipo_nombre': t.equipo.nombre,
                'equipo_serial': t.equipo.numero_serie,
                'cliente_id': t.equipo.cliente_id,
                'ubicacion': t.equipo.ubicacion,
                'canal': t.canal,
                'canal_display': t.get_canal_display(),
                'porcentaje_restante': t.porcentaje_restante,
                'nivel': t.nivel,
                'paginas_restantes': t.paginas_restantes,
                'capacidad_paginas': t.capacidad_paginas,
            }
            for t in toners_alerta
            if t.requiere_cambio
        ]
        return Response(resultado)


@extend_schema_view(
    list=extend_schema(summary='Listar tóneres'),
    retrieve=extend_schema(summary='Detalle de tóner'),
    create=extend_schema(summary='Crear tóner'),
    update=extend_schema(summary='Actualizar tóner'),
    partial_update=extend_schema(summary='Actualizar parcialmente'),
    destroy=extend_schema(summary='Eliminar tóner'),
)
class TonerViewSet(viewsets.ModelViewSet):
    queryset = Toner.objects.select_related('equipo').all()
    serializer_class = TonerSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['equipo', 'canal']
    permission_classes = [AllowAny]

    @extend_schema(
        summary='Registrar cambio de tóner (resetea a capacidad total)',
        request=CambioTonerSerializer,
        responses={200: TonerSerializer},
    )
    @action(detail=True, methods=['post'], url_path='cambiar')
    @transaction.atomic
    def cambiar_toner(self, request, pk=None):
        """
        Registra el cambio físico del tóner:
        - Guarda el historial de cambio
        - Resetea paginas_restantes a la capacidad total
        """
        toner = self.get_object()
        paginas_al_cambio = toner.paginas_restantes

        CambioToner.objects.create(
            toner=toner,
            fecha=request.data.get('fecha'),
            paginas_al_cambio=paginas_al_cambio,
            notas=request.data.get('notas', ''),
            realizado_por=request.data.get('realizado_por', ''),
        )

        toner.paginas_restantes = toner.capacidad_paginas
        toner.save(update_fields=['paginas_restantes', 'actualizado_en'])

        return Response(TonerSerializer(toner).data)

    @extend_schema(summary='Historial de cambios de un tóner')
    @action(detail=True, methods=['get'], url_path='historial')
    def historial_cambios(self, request, pk=None):
        toner = self.get_object()
        cambios = toner.cambios.order_by('-fecha')
        return Response(CambioTonerSerializer(cambios, many=True).data)


class LecturaContadorViewSet(viewsets.ModelViewSet):
    queryset = LecturaContador.objects.select_related('equipo').all()
    serializer_class = LecturaContadorSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['equipo', 'fecha']
    ordering_fields = ['fecha', 'contador']
    ordering = ['-fecha']
    permission_classes = [AllowAny]
