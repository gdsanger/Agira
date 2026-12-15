"""
CustomGPT Actions API Views.

This module provides HTTP API endpoints for CustomGPT Actions to interact with
Projects and Items. All endpoints require authentication via x-api-secret header.
"""
import logging
import json
from django.http import JsonResponse, Http404
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.core.exceptions import ValidationError

from core.models import Project, Item, ItemType, ItemStatus, User, UserRole
from core.services.rag import build_extended_context

logger = logging.getLogger(__name__)


# Header used by the Agira MCP server to identify the acting user.
MCP_USER_TOKEN_HEADER = 'HTTP_X_AGIRA_USER_TOKEN'
# Query parameter carrying the same token — Claude (Web) does not reliably pass
# custom headers through its MCP connector, so the personal connector URL uses
# `?token=<mcp_token>` and the MCP server may forward it unchanged.
MCP_USER_TOKEN_PARAM = 'token'
# OAuth access token of the acting user, forwarded by the MCP server when the
# client connected via OAuth (core/mcp_oauth.py). Takes precedence over the
# personal token; both ways stay supported side by side.
MCP_OAUTH_TOKEN_HEADER = 'HTTP_X_AGIRA_OAUTH_TOKEN'
# Public MCP URL the token was presented to (audience check, RFC 8707).
MCP_OAUTH_RESOURCE_HEADER = 'HTTP_X_AGIRA_OAUTH_RESOURCE'


# Sentinel distinguishing "not resolved yet" from the resolved value None
# (= valid request, but no user behind the token).
_MCP_UNRESOLVED = object()


def get_mcp_token(request):
    """Return the per-user MCP token carried by this request ('' if none).

    Header first, query parameter second: the header is the machine-to-machine
    path (MCP server -> Agira), the query parameter the one a user pastes into
    Claude.
    """
    token = request.META.get(MCP_USER_TOKEN_HEADER, '').strip()
    if not token:
        token = request.GET.get(MCP_USER_TOKEN_PARAM, '').strip()
    return token


def resolve_mcp_user(request):
    """
    Resolve the acting user from the per-user MCP token and cache it on the request.

    An OAuth access token (``x-agira-oauth-token``) wins over the personal token;
    otherwise the personal token (header, then ``?token=``) is used as before.

    Soft phase (#1119): a missing or unknown token is *not* an error. The request
    keeps working with the generic, org-level access it had before — we only log
    a warning so the switch to per-user tokens becomes visible before a follow-up
    issue turns it into a hard 401.

    Side effect:
        Sets `request.mcp_user` to the resolved User or None.

    Returns:
        User instance if a valid token was provided, otherwise None.
    """
    cached = getattr(request, 'mcp_user', _MCP_UNRESOLVED)
    if cached is not _MCP_UNRESOLVED:
        # Already resolved by the API middleware — don't query or warn twice.
        return cached

    oauth_token = request.META.get(MCP_OAUTH_TOKEN_HEADER, '').strip()
    if oauth_token:
        from core.mcp_oauth import resolve_access_token

        resolved = resolve_access_token(
            oauth_token, request.META.get(MCP_OAUTH_RESOURCE_HEADER, '').strip()
        )
        if resolved is None:
            logger.warning(
                'MCP request with an invalid or expired OAuth access token (%s) — '
                'falling back to anonymous org-level access.',
                request.path,
            )
            request.mcp_user = None
            return None
        request.mcp_user = resolved[0]
        return request.mcp_user

    token = get_mcp_token(request)
    if not token:
        logger.warning(
            'MCP request without a per-user token (%s) — falling back to anonymous '
            'org-level access. Users should switch to their personal connector URL.',
            request.path,
        )
        request.mcp_user = None
        return None

    user = User.objects.filter(mcp_token=token, active=True).first()
    if user is None:
        logger.warning(
            'MCP request with an unknown or inactive per-user token (%s) — falling '
            'back to anonymous org-level access.',
            request.path,
        )
    request.mcp_user = user
    return user


# Helper function to serialize Project model
def serialize_project(project):
    """
    Serialize a Project instance to a dictionary.
    
    Args:
        project: Project instance
        
    Returns:
        Dictionary with project data
    """
    return {
        'id': project.id,
        'name': project.name,
        'description': project.description,
        'status': project.status,
        'github_owner': project.github_owner,
        'github_repo': project.github_repo,
    }


# Helper function to serialize Item model
def serialize_item(item):
    """
    Serialize an Item instance to a dictionary.
    
    Args:
        item: Item instance
        
    Returns:
        Dictionary with item data
    """
    return {
        'id': item.id,
        'title': item.title,
        'description': item.description,
        'user_input': item.user_input,
        'solution_description': item.solution_description,
        'pr_description': item.pr_description,
        'status': item.status,
        'project_id': item.project_id,
        'type_id': item.type_id,
        'organisation_id': item.organisation_id,
        'requester_id': item.requester_id,
        'assigned_to_id': item.assigned_to_id,
        'responsible_id': item.responsible_id,
        'parent_id': item.parent_id,
        'solution_release_id': item.solution_release_id,
        'intern': item.intern,
        'implementation_provider': item.implementation_provider,
        'review_provider': item.review_provider,
        'suggested_model': item.suggested_model,
        'qualified_at': item.qualified_at.isoformat() if item.qualified_at else None,
        'qualification_result': item.qualification_result,
        'qualification_summary': item.qualification_summary,
        'created_at': item.created_at.isoformat() if item.created_at else None,
        'updated_at': item.updated_at.isoformat() if item.updated_at else None,
    }


# Helper function to serialize ExtendedRAGContext to dict
def serialize_rag_context(context):
    """
    Serialize an ExtendedRAGContext instance to a dictionary.

    Returns a backward-compatible structure with an `items` key (= all retrieved
    items) plus the richer layer_a/b/c and optimized_query fields.
    """
    result = context.to_dict()
    # Backward-compat alias so MCP clients reading `items` still work
    result['items'] = result['all_items']
    return result


# Projects Endpoints

@csrf_exempt
def api_projects_list(request):
    """
    GET /api/customgpt/projects
    
    List all projects.
    
    Returns:
        200: Array of Project objects
    """
    try:
        projects = Project.objects.all()
        return JsonResponse([serialize_project(p) for p in projects], safe=False)
    except Exception as e:
        logger.error(f"Error listing projects: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def api_item_types_list(request):
    """
    GET /api/customgpt/item-types

    Read-only list of the active item types (``id``, ``key``, ``name``,
    ``description``), so a client can pick a valid ``type_id`` for
    ``POST /projects/{id}/items`` instead of guessing a number.

    Returns:
        200: Array of item types, ordered by name
    """
    try:
        types = ItemType.objects.filter(is_active=True).order_by('name', 'id')
        return JsonResponse([
            {'id': t.id, 'key': t.key, 'name': t.name, 'description': t.description}
            for t in types
        ], safe=False)
    except Exception as e:
        logger.error(f"Error listing item types: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
def api_project_detail_handler(request, project_id):
    """
    Handle GET/PUT/PATCH for /api/customgpt/projects/{project_id}
    
    Dispatches to appropriate handler based on HTTP method.
    """
    if request.method == 'GET':
        return api_project_detail(request, project_id)
    elif request.method == 'PUT':
        return api_project_update_put(request, project_id)
    elif request.method == 'PATCH':
        return api_project_update_patch(request, project_id)
    else:
        return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def api_project_detail(request, project_id):
    """
    GET /api/customgpt/projects/{project_id}
    
    Get a specific project by ID.
    
    Args:
        project_id: Project ID
        
    Returns:
        200: Project object
        404: Project not found
    """
    try:
        project = Project.objects.get(id=project_id)
        return JsonResponse(serialize_project(project))
    except Project.DoesNotExist:
        return JsonResponse({'error': 'Project not found'}, status=404)
    except Exception as e:
        logger.error(f"Error getting project {project_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)



@csrf_exempt
def api_project_update_put(request, project_id):
    """
    PUT /api/customgpt/projects/{project_id}
    
    Update a project (full replacement).
    
    Args:
        project_id: Project ID
        
    Request Body:
        JSON object with project fields
        
    Returns:
        200: Updated Project object
        400: Invalid payload
        404: Project not found
    """
    try:
        project = Project.objects.get(id=project_id)
        
        # Parse request body
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload'}, status=400)
        
        # Update fields
        if 'name' in data:
            project.name = data['name']
        if 'description' in data:
            project.description = data['description']
        if 'status' in data:
            project.status = data['status']
        if 'github_owner' in data:
            project.github_owner = data['github_owner']
        if 'github_repo' in data:
            project.github_repo = data['github_repo']
        
        # Validate and save
        try:
            project.full_clean()
            project.save()
        except ValidationError as e:
            return JsonResponse({'error': str(e)}, status=400)
        
        return JsonResponse(serialize_project(project))
        
    except Project.DoesNotExist:
        return JsonResponse({'error': 'Project not found'}, status=404)
    except Exception as e:
        logger.error(f"Error updating project {project_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
def api_project_update_patch(request, project_id):
    """
    PATCH /api/customgpt/projects/{project_id}
    
    Update a project (partial update).
    
    Args:
        project_id: Project ID
        
    Request Body:
        JSON object with project fields to update
        
    Returns:
        200: Updated Project object
        400: Invalid payload
        404: Project not found
    """
    # For now, PATCH and PUT behave the same way (partial update)
    return api_project_update_put(request, project_id)


@csrf_exempt
def api_project_open_items(request, project_id):
    """
    GET /api/customgpt/projects/{project_id}/open-items
    
    List all items in a project with status != Closed.
    
    Args:
        project_id: Project ID
        
    Returns:
        200: Array of Item objects
        404: Project not found
    """
    try:
        # Verify project exists
        project = Project.objects.get(id=project_id)
        
        # Get all items excluding Closed status
        items = Item.objects.filter(
            project=project
        ).exclude(
            status=ItemStatus.CLOSED
        )
        
        return JsonResponse([serialize_item(item) for item in items], safe=False)
        
    except Project.DoesNotExist:
        return JsonResponse({'error': 'Project not found'}, status=404)
    except Exception as e:
        logger.error(f"Error getting open items for project {project_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


# Items Endpoints

@csrf_exempt
def api_item_detail_handler(request, item_id):
    """
    Handle GET/PUT/PATCH for /api/customgpt/items/{item_id}
    
    Dispatches to appropriate handler based on HTTP method.
    """
    if request.method == 'GET':
        return api_item_detail(request, item_id)
    elif request.method == 'PUT':
        return api_item_update_put(request, item_id)
    elif request.method == 'PATCH':
        return api_item_update_patch(request, item_id)
    else:
        return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def api_items_list(request):
    """
    GET /api/customgpt/items
    
    List all items (across all projects) with status != Closed.
    
    Returns:
        200: Array of Item objects
    """
    try:
        # Get all items excluding Closed status
        items = Item.objects.exclude(status=ItemStatus.CLOSED)
        return JsonResponse([serialize_item(item) for item in items], safe=False)
    except Exception as e:
        logger.error(f"Error listing items: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
def api_item_detail(request, item_id):
    """
    GET /api/customgpt/items/{item_id}
    
    Get a specific item by ID.
    
    Args:
        item_id: Item ID
        
    Returns:
        200: Item object
        404: Item not found
    """
    try:
        item = Item.objects.get(id=item_id)
        return JsonResponse(serialize_item(item))
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)
    except Exception as e:
        logger.error(f"Error getting item {item_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
def api_item_update_put(request, item_id):
    """
    PUT /api/customgpt/items/{item_id}
    
    Update an item (full replacement).
    
    Args:
        item_id: Item ID
        
    Request Body:
        JSON object with item fields
        
    Returns:
        200: Updated Item object
        400: Invalid payload
        404: Item not found
    """
    try:
        item = Item.objects.get(id=item_id)
        
        # Parse request body
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload'}, status=400)
        
        # Update fields
        if 'title' in data:
            item.title = data['title']
        if 'description' in data:
            item.description = data['description']
        if 'user_input' in data:
            item.user_input = data['user_input']
        if 'solution_description' in data:
            item.solution_description = data['solution_description']
        if 'pr_description' in data:
            item.pr_description = data['pr_description']
        if 'status' in data:
            item.status = data['status']
        if 'intern' in data:
            item.intern = data['intern']
        # Agent-queue provider/model fields (#1300); full_clean() below rejects
        # values outside the choices (review_provider '' = automatic).
        for field in ('implementation_provider', 'review_provider', 'suggested_model'):
            if field in data:
                setattr(item, field, data[field])
        
        # Handle foreign key fields
        if 'type_id' in data and data['type_id']:
            try:
                item.type = ItemType.objects.get(id=data['type_id'])
            except ItemType.DoesNotExist:
                return JsonResponse({'error': 'Invalid type_id'}, status=400)
        
        if 'assigned_to_id' in data:
            if data['assigned_to_id'] is None:
                item.assigned_to = None
            # For simplicity, we don't validate user existence here
            # The model's clean() method will handle validation

        if 'parent_id' in data:
            if data['parent_id']:
                try:
                    item.parent = Item.objects.get(id=data['parent_id'])
                except Item.DoesNotExist:
                    return JsonResponse({'error': 'Invalid parent_id'}, status=400)
            else:
                item.parent = None

        # Validate and save
        try:
            item.full_clean()
            item.save()
        except ValidationError as e:
            return JsonResponse({'error': str(e)}, status=400)
        
        return JsonResponse(serialize_item(item))
        
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)
    except Exception as e:
        logger.error(f"Error updating item {item_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
def api_item_update_patch(request, item_id):
    """
    PATCH /api/customgpt/items/{item_id}
    
    Update an item (partial update).
    
    Args:
        item_id: Item ID
        
    Request Body:
        JSON object with item fields to update
        
    Returns:
        200: Updated Item object
        400: Invalid payload
        404: Item not found
    """
    # For now, PATCH and PUT behave the same way (partial update)
    return api_item_update_put(request, item_id)


@csrf_exempt
@require_http_methods(['POST'])
def api_item_link_github_pr(request, item_id):
    """
    POST /api/customgpt/items/{item_id}/github-pr

    Link a GitHub pull request to an item via ``ExternalIssueMapping``.

    Only the PR number has to be supplied — owner/repo are resolved from the
    item's project (``GitHubService._get_repo_info``) and the rest of the PR
    reference (GitHub id, state, html_url) is resolved from the GitHub API,
    exactly like the existing "Link GitHub Issue/PR" UI action. Reuses
    ``GitHubService.upsert_mapping_from_github`` so the same
    create-or-update-in-place semantics (matched by GitHub id, then by
    item+kind+number) apply here — repeated calls for the same PR are
    idempotent and update the existing mapping instead of duplicating it.

    Request Body:
        {"pr_number": <int>}   # required, the GitHub PR number (not the Agira id)

    Returns:
        200: Existing mapping was updated.
             {"item_id", "mapping": {...}, "created": false}
        201: A new mapping was created.
             {"item_id", "mapping": {...}, "created": true}
        400: Missing/invalid pr_number, GitHub not configured/disabled for the
             item's project, or the PR could not be resolved on GitHub.
        404: Item not found.
    """
    from core.services.github.service import GitHubService
    from core.services.integrations.base import (
        IntegrationDisabled,
        IntegrationError,
        IntegrationNotConfigured,
    )

    try:
        item = Item.objects.get(id=item_id)
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    pr_number = data.get('pr_number')
    if pr_number is None or (isinstance(pr_number, str) and not pr_number.strip()):
        return JsonResponse({'error': 'pr_number is required'}, status=400)
    try:
        pr_number = int(pr_number)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'pr_number must be a valid integer'}, status=400)

    try:
        mapping = GitHubService().upsert_mapping_from_github(
            item=item,
            number=pr_number,
            kind='pr',
        )
    except ValueError as e:
        # e.g. the item's project has no github_owner/github_repo configured
        return JsonResponse({'error': str(e)}, status=400)
    except (IntegrationDisabled, IntegrationNotConfigured) as e:
        return JsonResponse({'error': str(e) or 'GitHub integration is not available'}, status=400)
    except IntegrationError as e:
        # Covers "PR not found on GitHub" (permanent 4xx) as well as auth/
        # rate-limit/temporary upstream failures — all are the caller's problem
        # to fix or retry, not a 500 on our side.
        return JsonResponse(
            {'error': f'Could not resolve GitHub PR #{pr_number}: {e}'}, status=400
        )
    except Exception as e:
        logger.error(f"Error linking GitHub PR #{pr_number} to item {item_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)

    created = getattr(mapping, 'was_created', False)
    return JsonResponse(
        {
            'item_id': item.id,
            'mapping': {
                'id': mapping.id,
                'kind': mapping.kind,
                'number': mapping.number,
                'github_id': mapping.github_id,
                'state': mapping.state,
                'html_url': mapping.html_url,
            },
            'created': created,
        },
        status=201 if created else 200,
    )


@csrf_exempt
def api_project_create_item(request, project_id):
    """
    POST /api/customgpt/projects/{project_id}/items
    
    Create a new item in a project.
    
    Args:
        project_id: Project ID
        
    Request Body:
        JSON object with item fields
        
    Returns:
        201: Created Item object
        400: Invalid payload
        404: Project not found
    """
    try:
        # Verify project exists
        project = Project.objects.get(id=project_id)
        
        # Parse request body
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload'}, status=400)
        
        # Validate required fields
        if 'title' not in data:
            return JsonResponse({'error': 'title is required'}, status=400)
        if 'type_id' not in data:
            return JsonResponse({'error': 'type_id is required'}, status=400)
        
        # Get item type
        try:
            item_type = ItemType.objects.get(id=data['type_id'])
        except ItemType.DoesNotExist:
            return JsonResponse({'error': 'Invalid type_id'}, status=400)

        # Resolve the parent item, if given
        parent = None
        if data.get('parent_id'):
            try:
                parent = Item.objects.get(id=data['parent_id'])
            except Item.DoesNotExist:
                return JsonResponse({'error': 'Invalid parent_id'}, status=400)

        # Resolve the acting MCP user and use them as `responsible`.
        # `responsible` requires the Agent role (see Item.clean); we guard
        # explicitly here so the caller gets a clear message instead of a
        # generic validation dump.
        responsible = resolve_mcp_user(request)
        if responsible is not None and responsible.role != UserRole.AGENT:
            return JsonResponse(
                {'error': f'User "{responsible.username}" cannot be set as responsible: '
                          f'requires the "Agent" role.'},
                status=400
            )

        # Create item
        item = Item(
            project=project,
            title=data['title'],
            type=item_type,
            description=data.get('description', ''),
            user_input=data.get('user_input', ''),
            solution_description=data.get('solution_description', ''),
            status=data.get('status', ItemStatus.INBOX),
            intern=data.get('intern', False),
            responsible=responsible,
            parent=parent,
        )
        
        # Validate and save
        try:
            item.full_clean()
            item.save()
        except ValidationError as e:
            return JsonResponse({'error': str(e)}, status=400)
        
        return JsonResponse(serialize_item(item), status=201)
        
    except Project.DoesNotExist:
        return JsonResponse({'error': 'Project not found'}, status=404)
    except Exception as e:
        logger.error(f"Error creating item in project {project_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def api_item_copy(request, item_id):
    """
    POST /api/customgpt/items/{item_id}/copy

    Copy an item into one or more other projects. The original stays
    unchanged; every copy is linked to it with a "Related" relation.

    Request Body:
        {"target_project_ids": [2, 3]}   (or {"target_project_id": 2})

    Returns:
        201: {"original_id": ..., "copies": [Item, ...]}
        400: Invalid payload / same project
        404: Item or project not found
    """
    from core.services.item_copy import copy_item_to_project, ItemCopyError
    from django.db import transaction

    try:
        item = Item.objects.select_related('project').get(id=item_id)
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)
    try:
        data = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    ids = data.get('target_project_ids')
    if ids is None and data.get('target_project_id') is not None:
        ids = [data['target_project_id']]
    if not ids or not isinstance(ids, list):
        return JsonResponse({'error': 'target_project_ids (list of project ids) is required'}, status=400)
    try:
        ids = list(dict.fromkeys(int(i) for i in ids))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'target_project_ids must be integers'}, status=400)
    projects = list(Project.objects.filter(id__in=ids))
    missing = set(ids) - {p.id for p in projects}
    if missing:
        return JsonResponse({'error': f'Project not found: {sorted(missing)}'}, status=404)
    if any(p.id == item.project_id for p in projects):
        return JsonResponse({'error': 'A target project is the original item\'s project; pick other projects'}, status=400)

    actor = resolve_mcp_user(request)
    try:
        with transaction.atomic():
            copies = [copy_item_to_project(item, p, actor=actor) for p in projects]
    except ItemCopyError as e:
        logger.warning(f"Copy of item {item_id} rejected: {e}")
        return JsonResponse({'error': 'Item could not be copied (validation failed in a target project)'}, status=400)
    except Exception as e:
        logger.error(f"Error copying item {item_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)
    return JsonResponse({'original_id': item.id, 'copies': [serialize_item(c) for c in copies]}, status=201)


@csrf_exempt
def api_item_context(request, item_id):
    """
    GET /api/customgpt/items/{item_id}/context
    
    Get RAG context for an item.
    
    This endpoint uses the existing RAG/AI logic to build context for the item,
    which can be used by CustomGPT for enhanced responses.
    
    Args:
        item_id: Item ID
        
    Returns:
        200: RAG context result as JSON
        404: Item not found
    """
    try:
        # Verify item exists
        item = Item.objects.get(id=item_id)

        # Use description as primary query, fall back to title (matches UI RAG button)
        query = (item.description or item.title or "").strip()
        if not query:
            return JsonResponse({'error': 'Item has no description or title to search with'}, status=400)

        # Build extended RAG context via the same pipeline as the UI RAG Retrieval button:
        # question-optimization-agent + parallel hybrid search + A/B/C-fusion.
        # item_id is intentionally omitted — it is DEPRECATED in build_extended_context
        # (Issue #395) and previously caused 0 results by filtering on parent_object_id.
        context = build_extended_context(
            query=query,
            project_id=str(item.project_id),
            current_item_id=str(item.id),
        )

        # Return the RAG result 1:1 as JSON
        return JsonResponse(serialize_rag_context(context))
        
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Item not found'}, status=404)
    except Exception as e:
        logger.error(f"Error getting context for item {item_id}: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def api_agent_queue_attention(request):
    """
    GET /api/customgpt/agent-queue/attention

    Read-only list of Agent Queue jobs that wait for a human: the board columns
    "Überprüfen" (unclear run, review deviation, review passed with hints) and
    "Merge fehlt" (PR not merged yet). Confirming or merging stays in Agira/GitHub.

    Returns:
        200: Array of attention cases (see ``claude_queue.attention.serialize``)
    """
    from core.services.claude_queue.attention import attention_cases

    try:
        return JsonResponse(attention_cases(), safe=False)
    except Exception as e:
        logger.error(f"Error listing agent queue attention cases: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def api_agent_queue_active(request):
    """
    GET /api/customgpt/agent-queue/active

    Read-only list of Agent Queue jobs in the board columns "Queued" and
    "Running" (incl. blocked in an epic chain, orchestrating, waiting for quota),
    running ones first.

    Returns:
        200: Array of jobs (see ``activity_overview.serialize_job``)
    """
    from core.services.activity_overview import active_queue_jobs

    try:
        return JsonResponse(active_queue_jobs(), safe=False)
    except Exception as e:
        logger.error(f"Error listing active agent queue jobs: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def api_items_overview(request):
    """
    GET /api/customgpt/items/overview?state=open|closed&days=7&limit=200

    Compact, read-only item list for dashboards: ``state=open`` (default) lists
    items that are not Closed, most recently changed first; ``state=closed``
    lists items closed within the last ``days`` days (default 7, max 90),
    newest first. ``limit`` defaults to 200 (max 500).

    Returns:
        200: ``{"items": [...], "total": n, "truncated": bool}``
        400: unknown ``state``
    """
    from core.services import activity_overview as overview

    state = request.GET.get('state', 'open')
    limit = overview.clamp(request.GET.get('limit'), overview.DEFAULT_LIMIT, overview.MAX_LIMIT)
    try:
        if state == 'open':
            return JsonResponse(overview.open_items(limit=limit))
        if state == 'closed':
            days = overview.clamp(
                request.GET.get('days'), overview.DEFAULT_CLOSED_DAYS, overview.MAX_CLOSED_DAYS)
            return JsonResponse(overview.recently_closed_items(days=days, limit=limit))
        return JsonResponse({'error': "state must be 'open' or 'closed'"}, status=400)
    except Exception as e:
        logger.error(f"Error listing item overview: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def api_agent_queue_merge_check(request):
    """
    GET /api/customgpt/agent-queue/merge-check

    Read-only: GitHub's state of the PR of every job in "Merge fehlt". Nothing is applied.
    """
    from core.services.claude_queue.merge_sync import check_merges

    try:
        return JsonResponse(check_merges(), safe=False)
    except Exception as e:
        logger.error(f"Error checking agent queue merges: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def api_agent_queue_record_merge(request, job_id):
    """
    POST /api/customgpt/agent-queue/jobs/{job_id}/record-merge

    Records the merge of the job's PR, exactly like "Merge nachtragen" in the queue: GitHub is
    asked first and nothing is recorded unless it reports the PR as merged. Never merges.

    Returns:
        200: recorded
        404: unknown job
        409: not recorded (no PR, no mapping, not merged on GitHub)
        502: GitHub could not be asked
    """
    from core.models import ClaudeQueueJob
    from core.services.claude_queue.merge_sync import record_merge

    job = ClaudeQueueJob.objects.select_related('item', 'project').filter(pk=job_id).first()
    if job is None:
        return JsonResponse({'error': f'Job {job_id} not found'}, status=404)
    answer = record_merge(job)
    if answer['recorded']:
        return JsonResponse(answer)
    status = 502 if answer['outcome'] == 'github_error' else 409
    return JsonResponse({**answer, 'error': answer['message']}, status=status)


@csrf_exempt
@require_http_methods(['GET'])
def api_oauth_token_info(request):
    """
    Tell the MCP server whether the forwarded OAuth access token is valid.

    The MCP server calls this (with the shared x-api-secret) before it serves a
    request that carries ``Authorization: Bearer``; ``active: false`` makes it
    answer 401 so the client refreshes or logs in again. Returns the user id and
    the remaining lifetime, never the token or any other secret.
    """
    from core.mcp_oauth import resolve_access_token

    token = request.META.get(MCP_OAUTH_TOKEN_HEADER, '').strip()
    resolved = resolve_access_token(token, request.META.get(MCP_OAUTH_RESOURCE_HEADER, '').strip())
    if resolved is None:
        return JsonResponse({'active': False})
    user, expires_in = resolved
    return JsonResponse({
        'active': True,
        'user_id': user.id,
        'username': user.username,
        'expires_in': expires_in,
    })
