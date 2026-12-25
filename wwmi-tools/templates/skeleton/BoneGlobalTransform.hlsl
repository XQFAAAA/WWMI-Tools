// WWMI Tools: apply the picked global transform object to the merged skeleton.
//
// The picked object transform (location / rotation / scale) is a global transform that acts
// outside the bone hierarchy. It is left-multiplied onto the final deformation matrices of all
// original bones after BoneMove.hlsl has completed the parent-child deformation calculations:
//     deformation' = global_transform * deformation
// Extra bones processed afterwards by BoneCopy.hlsl inherit the same transform through their parent
// accumulated deformation, and the transform cancels when decomposing a copied source bone.
//
// Bone matrices are stored as 3 float4 rows:
//     row0 = (m00, m01, m02, tx)
//     row1 = (m10, m11, m12, ty)
//     row2 = (m20, m21, m22, tz)

Buffer<float4> BoneGlobalTransform : register(t0); // R32G32B32A32_FLOAT, 3 rows of the picked object transform
RWBuffer<float4> MergedSkeleton : register(u6);   // R32G32B32A32_FLOAT, 3 float4 rows per bone

Texture1D<float4> IniParams : register(t120);

// Number of original bones present in the merged skeleton buffer
#define BoneCount IniParams[1].x
#define BoneIndexLimit 1024


struct AffineTransform
{
    float3x3 rotation;
    float3 translation;
};


AffineTransform LoadTransform(uint transform_index)
{
    uint offset = transform_index * 3;
    float4 row0 = BoneGlobalTransform[offset];
    float4 row1 = BoneGlobalTransform[offset + 1];
    float4 row2 = BoneGlobalTransform[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

AffineTransform LoadBone(uint bone_index)
{
    uint offset = bone_index * 3;
    float4 row0 = MergedSkeleton[offset];
    float4 row1 = MergedSkeleton[offset + 1];
    float4 row2 = MergedSkeleton[offset + 2];

    AffineTransform transform;
    transform.rotation = float3x3(row0.xyz, row1.xyz, row2.xyz);
    transform.translation = float3(row0.w, row1.w, row2.w);
    return transform;
}

void StoreBone(uint bone_index, AffineTransform transform)
{
    uint offset = bone_index * 3;
    MergedSkeleton[offset] = float4(transform.rotation[0], transform.translation.x);
    MergedSkeleton[offset + 1] = float4(transform.rotation[1], transform.translation.y);
    MergedSkeleton[offset + 2] = float4(transform.rotation[2], transform.translation.z);
}

AffineTransform Multiply(AffineTransform a, AffineTransform b)
{
    AffineTransform result;
    result.rotation = mul(a.rotation, b.rotation);
    result.translation = mul(a.rotation, b.translation) + a.translation;
    return result;
}


[numthreads(1, 1, 1)]
void main(uint3 thread_id : SV_DispatchThreadID)
{
    uint bone_count = min((uint)BoneCount, (uint)BoneIndexLimit);
    AffineTransform global_transform = LoadTransform(0);

    for (uint bone_index = 0; bone_index < bone_count; bone_index++)
    {
        AffineTransform deformation = LoadBone(bone_index);
        StoreBone(bone_index, Multiply(global_transform, deformation));
    }
    DeviceMemoryBarrier();
}
