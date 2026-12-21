from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Q, Value
from django.http import JsonResponse
from django.views.generic.detail import BaseDetailView
from django.views.generic.list import BaseListView

from movies.models import FilmWork, Roles


class MoviesApiMixin:
    model = FilmWork
    http_method_names = ['get']

    def get_queryset(self):
        return (
            FilmWork.objects.values(
                'id',
                'title',
                'description',
                'creation_date',
                'rating',
                'type',
            )
            .annotate(
                genres=ArrayAgg(
                    'genres__name',
                    filter=Q(genres__name__isnull=False),
                    distinct=True,
                    default=Value([]),
                ),
                actors=ArrayAgg(
                    'persons__full_name',
                    filter=Q(personfilmwork__role=Roles.ACTOR),
                    distinct=True,
                    default=Value([]),
                ),
                directors=ArrayAgg(
                    'persons__full_name',
                    filter=Q(personfilmwork__role=Roles.DIRECTOR),
                    distinct=True,
                    default=Value([]),
                ),
                writers=ArrayAgg(
                    'persons__full_name',
                    filter=Q(personfilmwork__role=Roles.WRITER),
                    distinct=True,
                    default=Value([]),
                ),
            )
            .order_by('-creation_date', 'id')
        )

    def render_to_response(self, context, **response_kwargs):
        return JsonResponse(context, **response_kwargs)


class MoviesListApi(MoviesApiMixin, BaseListView):
    paginate_by = 50

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        paginator = context['paginator']
        page = context['page_obj']
        return {
            'count': paginator.count,
            'total_pages': paginator.num_pages,
            'prev': page.previous_page_number() if page.has_previous() else None,
            'next': page.next_page_number() if page.has_next() else None,
            'results': list(context['object_list']),
        }


class MoviesDetailApi(MoviesApiMixin, BaseDetailView):
    def get_context_data(self, **kwargs):
        return self.object
